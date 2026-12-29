"""Which root ``.env`` names a profile's ``secrets.inherit_env`` may take (``env_loader.inherited_env``).

The names a profile lists are globs, so this module says what a glob may never reach: another profile's
messaging-platform identity, process-wide settings and the config backend's own credential.
"""
from __future__ import annotations

import asyncio
import functools
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Callable, NamedTuple

from hermes_cli.profile_env import is_global_env
from hermes_constants import hermes_home_key

logger = logging.getLogger(__name__)

_WARNED_INHERIT: set[str] = set()  # messages about a profile's inherit_env already logged
_MANIFEST_RECHECK_S = 30.0  # how long an in-place edit of a plugin manifest may go unseen


class _UserPlatformEnv(NamedTuple):
    dirs: tuple  # _plugin_dirs_stamp, read before the manifests
    checked: float  # time.monotonic() of the last look at every manifest
    stamp: tuple  # platform_manifest_stamp then
    secrets: frozenset[str]
    prefixes: tuple[str, ...]


_USER_PLATFORM_ENV: dict[str, _UserPlatformEnv] = {}  # by home key
_RECORDING = threading.Lock()  # held to swap one entry above, never during a look
_LOOKING: set[str] = set()  # home keys whose manifests a worker is looking at for an event loop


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


def _plugin_dirs_stamp(home: Path) -> tuple:
    """Changes when a plugin directory is added to or removed from *home*: two stats, whatever their number."""
    stamp = []
    for path in (home / "plugins", home / "plugins" / "platforms"):
        try:
            st = os.stat(path)
        except OSError:
            stamp.append(None)
        else:
            stamp.append((st.st_ino, st.st_mtime_ns))
    return tuple(stamp)


def _look_off_loop(home: Path, key: str) -> bool:
    """On an event loop: have a worker look at *home*'s manifests, one at a time. False off the loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False

    def look() -> None:
        try:
            _look_at_manifests(home, key)
        finally:
            _LOOKING.discard(key)

    if key not in _LOOKING:
        _LOOKING.add(key)
        try:
            loop.run_in_executor(None, look)
        except RuntimeError:  # the loop is shutting down: its last binds take the names as last read
            _LOOKING.discard(key)
    return True


def _user_platform_env(home: Path) -> tuple[frozenset[str], tuple[str, ...]]:
    """``(secrets, prefixes)`` of the platform plugins installed in *home*.

    A plugin directory added or removed counts at once. A manifest written into one already there counts at the
    first build ``_MANIFEST_RECHECK_S`` after the last look; on an event loop that build starts the look in a worker
    and a later one sees it. A look stats every manifest, each stat gives up the GIL, and on a busy gateway one look
    on the loop took seconds and got it killed by its liveness watchdog (t_487f7e0d)."""
    key = hermes_home_key(home)
    cached = _USER_PLATFORM_ENV.get(key)
    if cached is None or cached.dirs != _plugin_dirs_stamp(home) or (
            time.monotonic() - cached.checked >= _MANIFEST_RECHECK_S and not _look_off_loop(home, key)):
        cached = _look_at_manifests(home, key)
    return cached.secrets, cached.prefixes


def _look_at_manifests(home: Path, key: str) -> _UserPlatformEnv:
    """Stat every plugin manifest of *home*, read them again if one changed, and record the result.

    A look is recorded only when no other was since it began, so one that read a manifest before an edit never
    replaces one that read it after. Looks take no lock: reading a manifest can run provider discovery."""
    from hermes_cli.config import _platform_plugin_manifests, platform_manifest_secret_envs, platform_manifest_stamp
    from hermes_cli.profile_channels import platform_env_prefixes

    asked = time.monotonic()
    while True:
        cached = _USER_PLATFORM_ENV.get(key)
        dirs, now, stamp = _plugin_dirs_stamp(home), time.monotonic(), platform_manifest_stamp(home)
        if cached is not None and cached.stamp == stamp:
            found = cached._replace(dirs=dirs, checked=now)
        else:
            ids = {name for name, _manifest in _platform_plugin_manifests(home, "user")}
            prefixes = tuple(sorted({prefix for pid in ids for prefix in platform_env_prefixes(pid)}))
            found = _UserPlatformEnv(dirs, now, stamp, platform_manifest_secret_envs(home, "user"), prefixes)
        with _RECORDING:
            latest = _USER_PLATFORM_ENV.get(key)
            if latest is cached:
                _USER_PLATFORM_ENV[key] = found
                return found
        if latest is not None and latest.checked > asked:  # that look began after this call: as good as one of its own
            return latest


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

    The platform plugins of *homes* are asked for once per test made, not once per name: this runs on every build of a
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
