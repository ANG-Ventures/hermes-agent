"""One profile's secrets as one immutable snapshot, built by walking a declared precedence list.

``PROFILE_SECRET_PRECEDENCE`` is the order a profile's secret layers apply, lowest first: a name takes
its value from the highest layer that supplies it, and ``ProfileSecretSnapshot.provenance`` records
which layer that was. ``agent.secret_scope.build_profile_secret_scope`` and
``tui_gateway.launch_profile_policy.launch_secret_scope`` return a snapshot's ``as_env()``.

The layers are read raw, the walk picks each name's winner, and a ``${VAR}`` in a value a dotenv layer won
then resolves as ``load_hermes_dotenv`` resolves it (against the process env, or the caller's template env,
for the process's own profile; process-global names only for another; a templated name the managed file sets
but the managed layer left out takes the managed file's result). Only the process's own profile gets the
allow-all grant.

Process-global names (``profile_env.is_global_env``) never come from a profile's sources or a scope's managed
layer: a scope's readers take those from ``os.environ``. ``current_profile_secret_snapshot`` keeps both files'
process-global names for the process's own home, as the load applies them, and neither file's for another
(launch-only keys never). The launch process's
``.op.env`` and the project ``.env`` are not layers here (a routed profile never sees them); what the launch
process loaded from them is already in the launch env a caller passes.

``build_profile_secret_snapshot`` keeps the last snapshot of each home (``gateway.profile_secret_cache``) and
returns it while ``_inputs`` reads the same. A gateway asks several times a second for every profile it serves.
The launch profile's snapshot over its launch env is kept beside the one without, that env being one more input.
"""
from __future__ import annotations

import enum
import logging
import os
import threading
import time
from dataclasses import dataclass, field, fields
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Collection, Mapping, Optional

from hermes_cli import profile_env, profiles_run_elsewhere

logger = logging.getLogger(__name__)


class Layer(str, enum.Enum):
    """One source of a profile's secrets, in precedence order: a later member beats an earlier one."""

    LAUNCH_ENV = "launch_env"
    """The launch profile's own env (systemd ``Environment=``, ``op run``, docker ``-e``), only when the caller
    passes it: no other profile ever sees it."""
    ALLOW_ALL_BRIDGE = "allow_all_bridge"
    """The process's own profile's ``config.yaml`` ``allow_all_users`` grant, which lives only in
    ``os.environ`` (bridged by ``gateway.config_loader``)."""
    INHERITED_DOTENV = "inherited_dotenv"
    """The root profile's ``.env`` values whose names the profile's ``secrets.inherit_env`` lists and nothing of its
    own sets (``env_loader.inherited_env``), resolved within the root file. Empty without that setting."""
    SOURCE_FILL = "source_fill"
    """A name a secret source supplied but did not apply over the ``.env`` (``override_existing`` off, or the
    name in ``preserve_existing``): it fills a name the ``.env`` lacks or leaves empty once expanded and cleaned
    (the load treats both as unset), and a later ``.env`` edit beats it (the recorded value is what the name held
    at the load)."""
    PROFILE_DOTENV = "profile_dotenv"
    """``<home>/.env``, launch-only keys dropped, ``${VAR}`` expanded as the load expands it (a templated
    process-global name the managed ``.env`` also sets takes the managed file's value)."""
    SECRET_SOURCES = "secret_sources"
    """The names a secret source applied over the ``.env`` (``override_existing`` on, not in
    ``preserve_existing``) where its two records agree (``get_secret_source_record``), as
    ``load_hermes_dotenv`` / ``hydrate_profile_secret_sources`` recorded them."""
    MANAGED_DOTENV = "managed_dotenv"
    """The administrator-managed ``.env``: policy beats a user's own value, as in the launch process."""


PROFILE_SECRET_PRECEDENCE: tuple[Layer, ...] = tuple(Layer)


@dataclass(frozen=True)
class ProfileSecretSnapshot:
    """A profile's resolved secrets and, per name, the layer that put it in the snapshot. A templated value
    resolves as the load resolves it, so it can read another layer (a process-global name the managed ``.env``
    also sets resolves to the managed value under ``PROFILE_DOTENV``). Read-only: ``as_env()`` is the copy a
    caller may change."""

    home: Path
    values: Mapping[str, str] = field(repr=False)  # secrets: a traceback or log line showing a snapshot names none
    provenance: Mapping[str, Layer]

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", MappingProxyType(dict(self.values)))
        object.__setattr__(self, "provenance", MappingProxyType(dict(self.provenance)))

    def as_env(self) -> dict[str, str]:
        return dict(self.values)


def build_profile_secret_snapshot(hermes_home: Path, *, process_home: Optional[bool] = None,
                                  template_env: Optional[dict[str, str]] = None,
                                  launch_env: Optional[Mapping[str, str]] = None) -> ProfileSecretSnapshot:
    """*hermes_home*'s secrets, ``PROFILE_SECRET_PRECEDENCE`` applied in order.

    *process_home* says whether *hermes_home* is this process's own profile, for a caller that decided it by
    another rule (the plugin host's launcher, by the key remembered for the process's own path); by default it
    is ``profile_env.is_process_home``. *template_env* is what the process's own profile's ``.env`` templates
    resolve against in place of the live process env (``env_loader.dotenv_lookup_from``); a process-global key
    keeps the live env's value. *launch_env* is ``Layer.LAUNCH_ENV`` as given (process-global names already
    dropped); only ``launch_secret_scope`` passes it.

    Without *template_env*, the home's last snapshot is returned while nothing it was built from has changed."""
    from hermes_cli.config_backend import get_config_backend

    home = Path(hermes_home)
    # The switch is asked only with a snapshot to return: the first bind can be for the token that a remote config
    # backend's first read needs, which must read no config (``_bind_owner_secret_scope``).
    key = (str(home), process_home, launch_env is not None)
    # A remote config save binds this scope for its token: what is read here must not become the document that save
    # is compared with.
    with get_config_backend().preserve_read_base():
        if template_env is None and (key not in _CACHE or _cache_enabled(home)):
            return _cached_or_built(key, home, process_home, launch_env)
        _count(home, "built")
        return _build(home, process_home=process_home, template_env=template_env, launch_env=launch_env)


def _build(home: Path, *, process_home: Optional[bool], template_env: Optional[dict[str, str]] = None,
           launch_env: Optional[Mapping[str, str]] = None) -> ProfileSecretSnapshot:
    layers = _layers(home, process_home=process_home, launch_env=launch_env)
    return _walk(home, layers, process_home=process_home, template_env=template_env)


@dataclass(frozen=True, repr=False)  # holds secrets: never shown
class _Inputs:
    """Everything a snapshot is built from, as one comparable value. Each file is compared by its bytes, as
    ``profile_env.load_env_file`` does: a stat can stay equal across a same-size rewrite."""

    owned: bool
    elsewhere: tuple[bool, bool]
    own_env: tuple
    op_env: tuple
    managed_env: tuple
    root_env: tuple
    inherit_env: tuple[str, ...]
    plugin_manifests: tuple
    source_record: tuple
    process_env: tuple
    launch_env: Optional[dict[str, str]]


# (home as written, *process_home*, over a launch env or not) -> what its snapshot was built from, and the snapshot.
# Never shared by homes.
_CACHE: dict[tuple[str, Optional[bool], bool], tuple[_Inputs, ProfileSecretSnapshot]] = {}
_CACHE_KEPT = 256  # room for every profile of a host; a process that asks about more starts over


def _cache_enabled(home: Path) -> bool:
    """``gateway.profile_secret_cache`` in the root profile's ``config.yaml``, read before each reuse. Read raw: expanding a
    ``${VAR}`` there would ask for a snapshot again. A config that cannot be read turns the cache off."""
    from utils import is_truthy_value
    from hermes_cli.config_backend import ConfigBackendUnavailable, read_config_doc_readonly
    from hermes_constants import profile_layout_root

    try:
        section = (read_config_doc_readonly(profile_layout_root(home) / "config.yaml") or {}).get("gateway")
    except FileNotFoundError:
        return True
    except (Exception, ConfigBackendUnavailable):  # health: allow BLE001 -- a build reads everything afresh
        return False
    return is_truthy_value(section.get("profile_secret_cache") if isinstance(section, dict) else None, default=True)


def _cached_or_built(key: tuple[str, Optional[bool], bool], home: Path, process_home: Optional[bool],
                     launch_env: Optional[Mapping[str, str]]) -> ProfileSecretSnapshot:
    before = _inputs(home, process_home, launch_env)
    known = _CACHE.get(key)
    if known is not None and before is not None and known[0] == before:
        _count(home, "kept")
        return known[1]
    snapshot = _build(home, process_home=process_home, launch_env=launch_env)
    _count(home, "built", _changed(known[0], before) if known is not None and before is not None else "")
    # Kept under what was read before the build: a file written meanwhile, even back to the same bytes, has another
    # time and a source record is another object, so the next call builds again.
    if before is None:
        _CACHE.pop(key, None)
        return snapshot
    if len(_CACHE) >= _CACHE_KEPT:
        _CACHE.clear()
    _CACHE[key] = (before, snapshot)
    return snapshot


def _inputs(home: Path, process_home: Optional[bool], launch_env: Optional[Mapping[str, str]]) -> Optional[_Inputs]:
    """What a build of *home* would read now; None when that cannot be told, so nothing is kept. Every reader a
    build uses is asked here too, or its file is read: a new input of ``_layers`` belongs in this list."""
    from gateway.config_loader import bridged_allow_all_users
    from hermes_cli.config_backend import ConfigBackendUnavailable, get_config_backend
    from hermes_cli.env_inherit import _user_platform_env, inherit_patterns
    from hermes_cli.env_loader import _load_secrets_config, _retained_source_writes, without_inherited
    from hermes_cli.managed_scope import get_managed_dir, load_managed_env
    from hermes_constants import profile_layout_root

    root = profile_layout_root(home)
    try:
        owned = _owns(home, process_home)
        patterns = () if root == home else inherit_patterns(_load_secrets_config(home), home)
        managed_dir = get_managed_dir()
        own, op = _file(home / ".env"), _file(home / ".op.env")
        managed = _file(managed_dir / ".env") if managed_dir is not None else ()
        above = _file(root / ".env") if patterns else ()
        process_env: tuple = (bridged_allow_all_users(),)
        if any(b"$" in part for file in (own, managed, above) for part in file if isinstance(part, bytes)):
            if owned:  # its templates read the whole live environment
                return None
            process_env += (profile_env.global_env_snapshot(home),)
        return _Inputs(
            owned=owned,
            elsewhere=(profiles_run_elsewhere.home_runs_elsewhere(home),
                       bool(patterns) and profiles_run_elsewhere.home_runs_elsewhere(root)),
            own_env=own, op_env=op, managed_env=(managed_dir, managed, load_managed_env()), root_env=above,
            inherit_env=patterns,
            plugin_manifests=(*map(_user_platform_env, (root, home)),
                              get_config_backend().protected_env_names()) if patterns else (),
            source_record=(_source_record(home), _retained_source_writes(home)),
            process_env=process_env,
            # As its layer takes it, in a copy: what this process inherited from the root file is taken back out.
            launch_env=None if launch_env is None else without_inherited(launch_env, frozen_for=home),
        )
    except (Exception, ConfigBackendUnavailable):  # health: allow BLE001 -- the build meets it where it is handled
        return None


def _source_record(home: Path) -> tuple:
    """Another value whenever ``env_loader.get_secret_source_record`` may answer differently. The recorded mappings
    are replaced and never edited, so the mapping itself says it: one dropped and recorded again is a new one."""
    from hermes_cli import env_loader
    from hermes_constants import hermes_home_key

    key = hermes_home_key(home)
    with env_loader._SECRET_SOURCE_RECORD_LOCK:
        records = (env_loader._SECRET_SOURCE_VALUES_BY_HOME.get(key), env_loader._SECRET_SOURCE_RESTORE_BY_HOME.get(key))
    return tuple((id(record), record) for record in records)  # with the record, so its id is not used again


def _file(path: Path) -> tuple:
    """*path*'s bytes and which file they came from, or why it cannot be read."""
    try:
        with open(path, "rb") as handle:
            st = os.fstat(handle.fileno())
            return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, handle.read()
    except OSError as exc:
        return type(exc), exc.errno


def _changed(old: _Inputs, new: _Inputs) -> str:
    return ", ".join(f.name for f in fields(_Inputs) if getattr(old, f.name) != getattr(new, f.name))


_REPORT_EVERY_S = 600.0
_COUNTS: dict[str, dict[str, int]] = {}  # home name -> how often it was built / the kept one returned
_COUNT_LOCK = threading.Lock()
_counting_since = time.monotonic()


def _count(home: Path, what: str, changed: str = "") -> None:
    """Count one answer, and log the counts of every home each ten minutes. Names homes and inputs, no secret."""
    global _counting_since
    if changed:
        logger.debug("secret snapshot of %s built again: %s changed", home.name, changed)
    with _COUNT_LOCK:
        counts = _COUNTS.setdefault(home.name, {"built": 0, "kept": 0})
        counts[what] += 1
        elapsed = time.monotonic() - _counting_since
        if elapsed < _REPORT_EVERY_S:
            return
        report = dict(_COUNTS)
        _COUNTS.clear()
        _counting_since = time.monotonic()
    logger.info("secret snapshots in %.0f s (built/kept): %s", elapsed,
                ", ".join(f"{name} {n['built']}/{n['kept']}" for name, n in sorted(report.items())))


def _walk(home: Path, layers: Mapping[Layer, Mapping[str, str]], *, process_home: Optional[bool],
          template_env: Optional[dict[str, str]]) -> ProfileSecretSnapshot:
    values: dict[str, str] = {}
    provenance: dict[str, Layer] = {}
    for layer in PROFILE_SECRET_PRECEDENCE:
        for name, value in layers[layer].items():
            values[name] = value
            provenance[name] = layer
    _expand_winning_templates(home, values, provenance, layers=layers,
                              process_home=process_home, template_env=template_env)
    from hermes_cli.env_loader import cleaned_credential

    # A source fills a name the .env leaves empty as well as one it lacks: the load treats both as unset, once
    # it cleans the value. The values stay as written: only the readers clean them (``prefer_profile_value``).
    for name, value in layers[Layer.SOURCE_FILL].items():
        if provenance.get(name) is Layer.PROFILE_DOTENV and cleaned_credential(name, values[name]) == "":
            values[name], provenance[name] = value, Layer.SOURCE_FILL
    return ProfileSecretSnapshot(home, values, provenance)


def current_profile_secret_snapshot() -> ProfileSecretSnapshot:
    """The snapshot of the profile this code runs for: the active secret scope's home, else ``get_hermes_home()``.
    Empty in a frozen-policy worker, whose installed scope is its only source. Under multiplexing with no scope
    bound, only that home's own ``.env`` as written, as the readers read it before: no profile is named, so no
    source or managed value is lent. A home not the process's own sets no process-global name (the process's, as
    ``get_secret`` reads it); the process's own takes the managed ``.env``'s too, launch-only keys still dropped,
    as the load applies them over the user's. Built on every call, from the files as they are."""
    from agent.safe_worker_policy import worker_config_snapshot
    from agent.secret_scope import current_secret_scope, current_secret_scope_home, is_multiplex_active
    from hermes_constants import get_hermes_home

    home = Path(current_secret_scope_home() or get_hermes_home())
    if worker_config_snapshot() is not None:
        return ProfileSecretSnapshot(home, {}, {})
    if is_multiplex_active() and current_secret_scope() is None:
        own = profile_env.load_env_file(home / ".env")
        return ProfileSecretSnapshot(home, own, dict.fromkeys(own, Layer.PROFILE_DOTENV))
    owned = _owns(home, None)
    layers = _layers(home, process_home=owned, launch_env=None, process_globals=_DOTENV_LAYERS if owned else ())
    return _walk(home, layers, process_home=owned, template_env=None)


def reader_values(name: str) -> Mapping[str, str]:
    """The current profile's values for ``config.get_env_value_prefer_dotenv``, read once per picker listing
    (``shared_reads``). An ``op://`` reference is always read live: the reader records what it resolved to as this
    ``.env``'s value, and that is right only while the line is there."""
    from agent.secret_scope import current_secret_scope, current_secret_scope_home, is_multiplex_active
    from hermes_cli.shared_reads import live_reads, reads_are_shared, shared_read
    from hermes_constants import get_hermes_home

    def read() -> Mapping[str, str]:
        from hermes_cli.config import load_env
        load_env()  # notes the profile's redaction policy (``_note_policy``) and the .env values (``dotenv_revoked``)
        return current_profile_secret_snapshot().values

    values = shared_read(("profile_secrets", str(get_hermes_home()), str(current_secret_scope_home() or ""),
                          current_secret_scope() is None, is_multiplex_active()), read)
    if reads_are_shared() and (values.get(name) or "").lstrip().startswith("op://"):
        with live_reads():
            return read()
    return values


def prefer_profile_value(name: str, values: Mapping[str, str],
                         fallback: Callable[[str], Optional[str]]) -> Optional[str]:
    """*name* from a profile's snapshot *values*, cleaned as the load leaves ``os.environ`` (a credential's
    copy-paste non-ASCII stripped), else *fallback* (the scope-aware environ read); a blank value counts as unset.
    An unresolved ``op://`` reference yields to a set fallback (``op run`` resolves only into the process env)."""
    from agent.secret_scope import note_secret_read  # health: allow PLC0415 -- importing agent preloads jiter
    from hermes_cli.env_loader import cleaned_credential

    note_secret_read(name)
    value = cleaned_credential(name, values.get(name) or "")
    if value.lstrip().startswith("op://"):
        return fallback(name) or value
    return value if value.strip() else fallback(name)


def _layers(home: Path, *, process_home: Optional[bool], launch_env: Optional[Mapping[str, str]],
            process_globals: Collection[Layer] = (Layer.PROFILE_DOTENV,)) -> dict[Layer, dict[str, str]]:
    """Each layer's values as read, dotenv templates still raw: the walk decides which value wins first. A dotenv
    layer keeps its process-global names only if in *process_globals*: a scope's ``.env`` (whatever the file
    says), the readers' both files for the process's own home (as the load applies them) and neither for another."""
    from gateway.config_loader import bridged_allow_all_users
    from hermes_cli.env_loader import inherited_env, without_inherited
    from hermes_cli.managed_scope import load_managed_env  # fail-open: {} when no managed scope
    from hermes_constants import is_launch_only_env_key

    def dotenv_layer(layer: Layer, values: Mapping[str, str]) -> dict[str, str]:
        # Launch-only keys are never profile secrets (#135200): direct scope.get readers (platform_gate_env
        # under multiplexing) don't consult is_global_env, so a planted entry would otherwise be readable.
        keep_global = layer in process_globals
        return {k: v for k, v in values.items()
                if not is_launch_only_env_key(k) and (keep_global or not profile_env.is_global_env(k))}

    dotenv = dotenv_layer(Layer.PROFILE_DOTENV, profile_env.load_env_file(home / ".env"))
    managed = dotenv_layer(Layer.MANAGED_DOTENV, load_managed_env())
    try:
        from hermes_cli.env_loader import get_secret_source_record
        sources, overrides = get_secret_source_record(home)
    except Exception:  # health: allow BLE001 -- moved as is from build_profile_secret_scope: a scope builds without sources
        sources, overrides = {}, frozenset()
    sources = {k: v for k, v in sources.items() if not profile_env.is_global_env(k)}
    if profiles_run_elsewhere.home_runs_elsewhere(home):  # that backend's, as its .env is
        sources = {}
    bridged = bridged_allow_all_users()
    # A secondary never inherits the process's own profile's grant (#80099 class).
    owned_grant = bridged is not None and _owns(home, process_home)
    return {
        # What the launch process itself inherited is the next layer's to supply, from the root file as it is now.
        Layer.LAUNCH_ENV: without_inherited(launch_env or {}, frozen_for=home),
        Layer.ALLOW_ALL_BRIDGE: {"GATEWAY_ALLOW_ALL_USERS": bridged} if owned_grant else {},
        Layer.INHERITED_DOTENV: inherited_env(home),
        Layer.SOURCE_FILL: {k: v for k, v in sources.items() if k not in overrides},
        Layer.PROFILE_DOTENV: dotenv,
        Layer.SECRET_SOURCES: {k: v for k, v in sources.items() if k in overrides},
        Layer.MANAGED_DOTENV: managed,
    }


def _owns(home: Path, process_home: Optional[bool]) -> bool:
    """*process_home* when a caller decided it, else whether *home* is where the process's own path leads now.
    Asked only where an answer is needed: it resolves both paths."""
    return profile_env.is_process_home(home) if process_home is None else process_home


_DOTENV_LAYERS = (Layer.PROFILE_DOTENV, Layer.MANAGED_DOTENV)


def _expand_winning_templates(home: Path, values: dict[str, str], provenance: Mapping[str, Layer], *,
                              layers: Mapping[Layer, Mapping[str, str]], process_home: Optional[bool],
                              template_env: Optional[dict[str, str]]) -> None:
    """Resolve ``${VAR}`` / ``${VAR:-default}`` in each value a dotenv layer won, in place, with
    ``load_hermes_dotenv``'s own resolver, so the scope and ``os.environ`` agree on what a file says:
    ``TELEGRAM_HOME_CHANNEL=${TELEGRAM_USER_ID}`` otherwise reached cron delivery as the literal template
    (#137080). A value another layer won (a secret source's) is used as given.

    Another profile's fallback is limited to process-global vars: the launch process's shell exports
    and external secrets are the launch profile's, and ``${OPENAI_API_KEY:-default}`` in a satellite must take its
    default, never the gateway's key."""
    templated = [k for k, v in values.items() if provenance[k] in _DOTENV_LAYERS and "${" in v]
    if not templated:
        return
    from hermes_cli.env_loader import resolve_home_dotenv_layers
    owned = _owns(home, process_home)
    # A process-global key is read from os.environ, where the dotenv load expanded it against the live env: with
    # a template env it keeps that expansion, and a later line naming it sees it.
    live_names = profile_env.is_global_env if owned and template_env is not None else None
    # The launch environment already reflects its sources. A satellite has only its private source record.
    own, managed = resolve_home_dotenv_layers(
        home, process_home=owned, lookup_env=template_env if owned else None, live_names=live_names,
        source_fill=None if owned else layers[Layer.SOURCE_FILL],
        source_overrides=None if owned else layers[Layer.SECRET_SOURCES],
    )
    # A name the managed file sets but the managed layer left out (a process-global one, or every name when the
    # layer could not read the file) resolves through the managed file's value, as the load publishes it. Every
    # other profile winner keeps its own file's resolution; references inside that file resolve within it.
    managed_dropped = {k: v for k, v in managed.items() if k not in layers[Layer.MANAGED_DOTENV]}
    resolved = {Layer.PROFILE_DOTENV: {**own, **managed_dropped}, Layer.MANAGED_DOTENV: managed}
    for name in templated:
        if name in resolved[provenance[name]]:
            values[name] = resolved[provenance[name]][name]
