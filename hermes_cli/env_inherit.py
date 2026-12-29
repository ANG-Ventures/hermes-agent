"""Which root ``.env`` names a profile's ``secrets.inherit_env`` may take (``env_loader.inherited_env``).

The names a profile lists are globs, so this module says what a glob may never reach: another profile's
messaging-platform identity, process-wide settings and the config backend's own credential.
"""
from __future__ import annotations

import functools
import logging
import re
from collections.abc import Iterable
from pathlib import Path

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


def never_inherited(name: str, homes: tuple[Path, ...]) -> bool:
    """Whether *name* stays each profile's own whatever its list says: process-global and launch-only settings, the
    config backend's selector and credential (D32), a credential a parent mints per process, and every
    messaging-platform name (two profiles holding one bot token fight over the bot). In any letter case."""
    return bool(never_inherited_names((name,), homes))


def never_inherited_names(names: Iterable[str], homes: tuple[Path, ...]) -> frozenset[str]:
    """Those of *names* that :func:`never_inherited` bars. Each home's platform plugin manifests are stamped once
    for the whole list: stamping them per name cost a directory scan and a stat per plugin for every key of the
    root ``.env``, on the gateway's event loop, for every profile it serves."""
    from hermes_cli.config_backend import BACKEND_ENV, get_config_backend
    from hermes_cli.env_loader import _SPAWN_CREDENTIAL_KEYS

    core_names, core_prefixes = _core_platform_env()
    protected = {protected_name.upper() for protected_name in get_config_backend().protected_env_names()}
    user = None  # read on the first name the cheaper rules do not bar, as before
    barred = set()
    for name in names:
        folded = name.upper()  # Windows env names are case-insensitive: ``Path`` in the root file is PATH there
        if (is_global_env(folded) or folded == BACKEND_ENV or folded in _SPAWN_CREDENTIAL_KEYS
                or folded in core_names or folded.startswith(core_prefixes) or folded in protected):
            barred.add(name)
            continue
        if user is None:
            user = tuple(map(_user_platform_env, homes))
        if any(folded in secrets or folded.startswith(prefixes) for secrets, prefixes in user):
            barred.add(name)
    return frozenset(barred)