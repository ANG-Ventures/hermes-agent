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
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Callable, NamedTuple

from hermes_cli.profile_env import is_global_env
from hermes_constants import profile_layout_root, hermes_home_key

logger = logging.getLogger(__name__)

_WARNED_INHERIT: set[tuple[str, object]] = set()  # (message, state) about a profile's inherit_env already logged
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
_LOOK_FAILED: dict[str, float] = {}  # home key -> time.monotonic() when a worker's look last raised


def warn_once(message: str, state: object = None) -> None:
    """Log *message* once per *state* of what it is about."""
    if (message, state) not in _WARNED_INHERIT:
        _WARNED_INHERIT.add((message, state))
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


def listed_patterns(home: Path, elsewhere: bool | None = None) -> tuple[str, ...]:
    """The patterns *home*'s config lists: none for the root profile, for a home a plugin runs elsewhere (*elsewhere*
    is a caller's answer to that; None asks) or for a config that cannot be read (the load's own read reports it)."""
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from hermes_cli.env_loader import _home_runs_elsewhere, _load_secrets_config

    if profile_layout_root(home) == home or (_home_runs_elsewhere(home) if elsewhere is None else elsewhere):
        return ()
    try:
        return inherit_patterns(_load_secrets_config(home), home)
    except (Exception, ConfigBackendUnavailable):  # health: allow BLE001 -- the load's own config read reports it
        return ()


def managed_values(home: Path) -> dict[str, str]:
    """The managed ``.env`` as a load of *home* resolves it: over the home's own file and what its secret sources
    supplied."""
    from hermes_cli.env_loader import get_secret_source_record, resolve_home_dotenv_layers

    values, overrides = get_secret_source_record(home)
    values = {name: value for name, value in values.items() if not is_global_env(name)}
    return resolve_home_dotenv_layers(
        home, source_fill={n: v for n, v in values.items() if n not in overrides},
        source_overrides={n: v for n, v in values.items() if n in overrides})[1]


class _Beside(NamedTuple):
    """What ``/reload`` does not read again, so what the last load left there stands."""

    files: dict[str, str]  # what .op.env or a project .env set, or was skipped for, where the profile's own file does not name it
    sources: dict[str, str]  # what a secret source set, where the profile's own file does not beat it
    under_managed: dict[str, str]  # both as that load's managed file saw them


def _beside_own_file(home: Path) -> _Beside:
    """The :class:`_Beside` of the process's own *home*. A line deleted from its file stands no longer. Caller holds
    the publication lock."""
    from hermes_cli import env_loader as loader
    from hermes_cli.config_env_refs import process_env_key
    from hermes_cli.profile_env import load_env_file

    load_pass, paths, held = loader._LAST_LOAD.get(hermes_home_key(home), (None, (), {}))
    own = {process_env_key(name): value for name, value in load_env_file(home / ".env").items()}
    overrides = loader.get_secret_source_record(home)[1]
    files, seen = {}, {}
    for path in paths:  # the later one lies above
        for name in load_env_file(path).keys() - own.keys():
            value, published = loader._DOTENV_LAYERS.get(name, {}).get(loader._env_path_key(path), (None, None))
            launch = (loader._LAUNCH_ENVIRON or {}).get(name)  # this layer was skipped for it
            if os.environ.get(name) in {loader.cleaned_credential(name, v) for v in (value, launch) if v is not None}:
                files[name] = os.environ[name]
            if value is not None and published == load_pass:
                seen[name] = value

    def above_own(values: dict[str, str]) -> dict[str, str]:
        return {name: value for name, value in values.items() if name in overrides or not own.get(name)}

    return _Beside(files, above_own({name: os.environ[name] for name in loader._retained_source_writes(home)}),
                   {**seen, **above_own(held)})


def reload_inherited_env(home: Path) -> tuple[set[str], set[str]]:
    """``/reload``'s ``env_loader.publish_inherited_env``: the names it or the managed ``.env`` set, whose value beats
    the profile's own line, and the names something ``/reload`` does not read again still holds, which it leaves alone.

    For a profile that lists any name every layer of the last load is honoured in its order, so ``/reload`` with no
    file changed changes nothing. For any other only the listed names' part applies, and there are none."""
    from hermes_cli import env_loader as loader
    from hermes_cli.config_env_refs import process_env_key
    from hermes_cli.managed_scope import load_managed_env

    if not listed_patterns(home):
        return set(loader.publish_inherited_env(home)), set()
    with loader.dotenv_publication_lock():  # not across the reads below: they can run plugin discovery
        beside = _beside_own_file(home)
    inherited = loader.inherited_env(home).keys() - beside.files.keys()
    loader.publish_inherited_env(home, only=inherited)
    managed = set(map(process_env_key, load_managed_env()))
    if managed:
        with loader.dotenv_publication_lock():
            lookup_env = loader.dotenv_lookup_from(dict(os.environ), loader.dotenv_publication_record())
        loader._apply_managed_env(resolved=loader.resolve_home_dotenv_layers(
            home, lookup_env=lookup_env, source_overrides=beside.under_managed)[1])
    return inherited | managed, (beside.files.keys() | beside.sources.keys()) - managed


def launch_source_writes(home: Path) -> dict[str, str | None]:
    """What a secret source of *home* wrote into the launch env ``launch_profile_policy`` passes: the frozen one under
    multiplexing, whose own record says it (a source first loaded since never wrote there), else ``os.environ``."""
    from agent.secret_scope import is_multiplex_active
    from hermes_cli.env_loader import _launch_policy, _retained_source_writes

    policy = _launch_policy() if is_multiplex_active() else None
    if policy is not None:
        writes = policy._launch_env_source_writes(hermes_home_key(home))
        return {name: value for name, (_source, value) in writes.items()}
    return {name: os.environ.get(name) for name in _retained_source_writes(home)}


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
    """On an event loop: have a worker look at *home*'s manifests, one at a time, and after a look that raised not
    again for ``_MANIFEST_RECHECK_S``. False off the loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    from hermes_cli.config_backend import ConfigBackendUnavailable

    def look() -> None:
        try:
            _look_at_manifests(home, key)
        except (Exception, ConfigBackendUnavailable) as exc:  # health: allow BLE001 -- nobody awaits this look
            _LOOK_FAILED[key] = time.monotonic()
            _warn_look_failed(home, key, exc)
        finally:
            _LOOKING.discard(key)

    failed = _LOOK_FAILED.get(key)
    if key not in _LOOKING and (failed is None or time.monotonic() - failed >= _MANIFEST_RECHECK_S):
        _LOOKING.add(key)
        try:
            loop.run_in_executor(None, look)
        except RuntimeError:  # the loop is shutting down: its last binds take the names as last read
            _LOOKING.discard(key)
    return True


def _warn_look_failed(home: Path, key: str, exc: BaseException) -> None:
    """Say once per state of *home*'s manifests that they cannot be read, naming those changed since the last look."""
    from hermes_cli.config import platform_manifest_stamp

    stamp, known = platform_manifest_stamp(home), _USER_PLATFORM_ENV.get(key)
    changed = [path for _name, path, _signature in set(stamp).difference(known.stamp if known else ())]
    warn_once(f"{home}: cannot read its platform plugin manifests ({type(exc).__name__}); the secret names they declared "
              f"before stay protected from secrets.inherit_env. Changed since: {', '.join(sorted(changed)) or 'none'}",
              stamp)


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

    A look is recorded only when no other was since it began. If one was and it read something else, neither is known
    to be the newer, so this one looks again. Looks take no lock: reading a manifest can run provider discovery."""
    from hermes_cli.config import _platform_plugin_manifests, platform_manifest_secret_envs, platform_manifest_stamp
    from hermes_cli.profile_channels import platform_env_prefixes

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
        if latest is not None and latest[2:] == found[2:]:  # the same manifests, stamp and names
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


def inherited_env_counts(home: Path) -> tuple[int, int] | None:
    """How many root names *home* inherits, and how many more its patterns match but :func:`never_inherited` keeps
    back. None for the root profile and for one that lists no name."""
    from hermes_cli.env_loader import _load_secrets_config, inherited_env, load_env_file, profile_layout_root

    root = profile_layout_root(home)
    patterns = () if root == home else inherit_patterns(_load_secrets_config(home), home)
    if not patterns:
        return None
    matched = [name for name in load_env_file(root / ".env") if any(fnmatchcase(name, p) for p in patterns)]
    return len(inherited_env(home)), sum(map(never_inherited((root, home)), matched))
