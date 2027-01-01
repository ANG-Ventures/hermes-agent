"""``/reload`` for a profile that lists ``secrets.inherit_env`` names: what a fresh load of its files would give.

:func:`note_load` ends every ``load_hermes_dotenv`` with a receipt of the files that load read. :func:`replay` reads
the same files again. If none changed, ``/reload`` leaves every name as the load left it. If one did, each name a layer
sets, or once set, gets what a process started now with the same launch environment would load, so no value outlives the
line it came from. Secret sources are not asked again: what they last wrote stands for them.

A profile that lists no name keeps ``reload_env``'s own rules, and nothing here applies to it.
"""
from __future__ import annotations

import hashlib
import os
from collections.abc import Collection, Mapping, Set
from pathlib import Path
from typing import NamedTuple

from hermes_cli.config_env_refs import process_env_key
from hermes_cli.dotenv_parser import outside_env_reads
from hermes_cli.env_inherit import listed_patterns
from hermes_cli.profile_env import is_global_env, load_env_file
from hermes_constants import is_launch_only_env_key, hermes_home_key


class _Receipt(NamedTuple):
    """The last load or ``/reload`` of a home. Digests only: this is not a second store of secrets."""

    project: Path | None  # the project .env a load of the home last named; a later load without one keeps it
    layers: tuple[str, ...] | None  # what each layer held; None: a layer changed since the names were last settled
    left: Mapping[str, str]  # every name a layer set since the process started -> what os.environ was left with
    passes: frozenset[str] = frozenset()  # the names whose own line has handed on the value they already held
    over: frozenset[tuple[str, str]] = frozenset()  # (name, source): what a source wrote over the files, kept if it fails


_RECEIPTS: dict[str, _Receipt] = {}  # by home key


class _Layers(NamedTuple):
    inherited: dict[str, str]
    own: list | None  # (name, raw value) pairs; None: no such file
    op: list | None
    project: list | None
    managed: list | None  # of one that cannot be read: the names it set when it could, without values
    fills: dict[str, str]  # what a secret source wrote where nothing else had a value
    overrides: dict[str, str]  # and what it wrote over the files
    supplied: tuple[str, ...]  # every name a source supplies, one it left to another value included


class _Set(NamedTuple):
    value: str | None  # None: unset
    base: str | None  # what the name holds without any layer, or without the managed one if a source wrote it
    layer: str  # "launch" (no layer sets it), "inherited", "source" or "file"


class _Beneath(NamedTuple):
    """A name a secret source supplies, as a load's files find it: the source comes after them."""

    values: frozenset[str]  # what it holds once the source is done
    seen: str | None  # what a file's ``${VAR}`` sees in a fresh process: the inherited value, else *base*
    base: str | None  # what it holds without any layer


class LoadAgain(NamedTuple):
    """How a load of a home sets what an earlier one set, so that it gives what the first load of a fresh process would:
    ``.op.env`` and the project file only fill gaps, and their own earlier output is no longer there to fill; and no
    file's ``${VAR}`` sees what a secret source wrote, which comes after the files. Without this their names stay peeled
    out of what a later line's or a managed pin's ``${VAR}`` sees. Only for a profile that lists a name; any other loads
    as it always did."""

    refill: bool = False
    project: Path | None = None  # what the last load that named one read: its keys are still in the environment
    beneath: Mapping[str, _Beneath] = {}  # by each name a secret source supplies
    pins: Mapping[str, str] = {}  # the managed values to keep: their file cannot be read
    held: Mapping[str, str] = {}  # what an overriding source last wrote
    displaced: Mapping[str, str | None] = {}  # what this load's files gave where :meth:`hold` put that back

    @classmethod
    def of(cls, home: Path, elsewhere: bool) -> LoadAgain:
        if not listed_patterns(home, elsewhere):
            return cls()
        last = _RECEIPTS.get(hermes_home_key(home))
        return cls(True, last.project if last else None, _beneath(home, last, elsewhere), refused_managed_pins(),
                   _source_writes(home)[1])

    @property
    def listed(self) -> LoadAgain | None:
        return self if self.refill else None

    def lookup(self, load_pass: int) -> dict[str, str]:
        """What a file's ``${VAR}`` resolves against, and whose gaps ``.op.env`` and the project file fill. Caller
        holds the publication lock."""
        from hermes_cli import env_loader as loader

        env = loader._dotenv_lookup_env(load_pass)
        for name, (values, seen, _base) in self.beneath.items():
            record = loader._DOTENV_PUBLISHED.get(name)
            if env.get(name) not in values or (record and record[2] == load_pass and env.get(name) == record[1]):
                continue  # a file of this load set it, or code of this process did since
            env.pop(name, None)
            if seen is not None:
                env[name] = seen
        return env

    def baseline(self, name: str, value: str | None) -> str | None:
        """*value*, what *name* held before a file's line, unless a secret source put it there."""
        beneath = self.beneath.get(name)
        return beneath.base if beneath and value in beneath.values else value

    def hold(self) -> LoadAgain:
        """Put an overriding source's values back over the files before the source is asked again: they stand if it
        cannot answer."""
        displaced = {name: os.environ.get(name) for name, value in self.held.items() if os.environ.get(name) != value}
        os.environ.update({name: self.held[name] for name in displaced})
        return self._replace(displaced=displaced)

    def refill_sources(self, home: Path) -> None:
        """Give a name the files left blank, or at the inherited value, which is below every source, what a source that
        fills gaps wrote there: it is asked only once."""
        from hermes_cli.env_loader import get_secret_source_values

        fills, overrides = _source_writes(home) if self.refill else ({}, {})
        for name, value in self.displaced.items():
            if name not in overrides:  # it answered, and no longer writes this name over the files
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        supplied = get_secret_source_values(home).keys() | fills.keys()  # this load may have asked the sources again
        for name, (_values, seen, base) in self.beneath.items():
            if name in supplied and seen != base and os.environ.get(name) == seen:
                if (value := overrides.get(name) or base or fills.get(name)) is None:
                    del os.environ[name]
                else:
                    os.environ[name] = value
        for name, value in fills.items():
            if not os.environ.get(name):
                os.environ[name] = value

    def op_token(self, load_pass: int) -> bool:
        """Whether the token ``.op.env`` is skipped for is there without it."""
        from hermes_cli.env_loader import dotenv_publication_lock

        with dotenv_publication_lock():
            return bool((self.lookup(load_pass) if self.refill else os.environ).get("OP_SERVICE_ACCOUNT_TOKEN"))

    def apply_managed(self, load_pass: int) -> None:
        """The managed ``.env``, last. One that cannot be read takes no pin back, whether or not it fails the load."""
        from hermes_cli import env_loader as loader

        try:
            loader._apply_managed_env(load_pass=load_pass)
        finally:
            with loader.dotenv_publication_lock():
                for name, value in self.pins.items():
                    current, record = os.environ.get(name), loader._DOTENV_PUBLISHED.get(name)
                    base = record[0] if record and record[1] == current else current
                    os.environ[name] = value
                    loader._DOTENV_PUBLISHED[name] = (self.baseline(name, base), value, load_pass)


def _digest(value: object) -> str:
    return hashlib.sha256(repr(value).encode("utf-8", "surrogatepass")).hexdigest()


def _digests(layers: _Layers) -> tuple[str, ...]:
    return tuple(map(_digest, layers))


def _assignments(path: Path | None) -> list | None:
    from hermes_cli.env_loader import _dotenv_assignments

    try:
        return None if path is None else _dotenv_assignments(path)
    except OSError:
        return None


def _names(file: list | None) -> set[str]:
    """What the lines of *file* set, as ``os.environ`` spells it. A file's own ``${VAR}`` sees its spelling."""
    return {process_env_key(name) for name, _value in file or ()}


def _managed_file() -> Path | None:
    from hermes_cli import managed_scope

    managed_dir = managed_scope.get_managed_dir()
    return None if managed_dir is None else managed_dir / ".env"


def refused_managed_pins() -> dict[str, str]:
    """What the managed ``.env`` last set, when it is there but cannot be read: only a file known to be gone takes its
    pins back. Empty otherwise."""
    from hermes_cli import env_loader as loader, managed_scope

    try:
        if (path := _managed_file()) is None:
            managed_scope._raise_if_managed_dir_unreadable()
            return {}
        with open(path, "rb"):
            return {}
    except (FileNotFoundError, NotADirectoryError):
        return {}
    except OSError:
        with loader.dotenv_publication_lock():
            records = {name: loader._DOTENV_PUBLISHED.get(name) for name in map(process_env_key, loader._MANAGED_DOTENV_KEYS)}
            pins = {name: record[1] if record else os.environ.get(name) for name, record in records.items()}
        return {name: value for name, value in pins.items() if value is not None}


def _source_writes(home: Path) -> tuple[dict[str, str], dict[str, str]]:
    """What *home*'s secret sources wrote where nothing else had a value, and what they wrote over the files. The
    loader forgets which it was when a source is asked again and fails, so the last load's receipt tells, unless the
    source has since left the name to another value."""
    from hermes_cli import env_loader as loader

    key = hermes_home_key(home)
    writes, skipped = loader._SECRET_SOURCE_WRITES_BY_HOME.get(key, {}), loader._SKIPPED_SOURCE_VALUES_BY_HOME.get(key, {})
    over = loader.get_secret_source_record(home)[1] | {
        name for name, source in (_RECEIPTS[key].over if key in _RECEIPTS else ())
        if name in writes and writes[name][0] == source and (source, name) not in skipped}
    return ({n: value for n, (_source, value, _prior) in writes.items() if n not in over},
            {n: value for n, (_source, value, _prior) in writes.items() if n in over})


def _over(home: Path) -> frozenset[tuple[str, str]]:
    from hermes_cli import env_loader as loader

    writes = loader._SECRET_SOURCE_WRITES_BY_HOME.get(hermes_home_key(home), {})
    return frozenset((name, writes[name][0]) for name in _source_writes(home)[1])


def _read_layers(home: Path, project: Path | None, elsewhere: bool | None = None) -> _Layers:
    """Not under the publication lock: which names may be inherited can run plugin discovery."""
    from hermes_cli import env_loader as loader

    fills, overrides = _source_writes(home)
    supplied = {*loader.get_secret_source_values(home), *fills, *overrides}
    own, op, managed = _assignments(home / ".env"), _assignments(home / ".op.env"), _assignments(_managed_file())
    if pins := refused_managed_pins():
        managed = [(name, None) for name in sorted(pins)]
    inherited = loader.inherited_env(home, elsewhere=elsewhere)
    if supplied:  # inherited_env leaves these out, but the files' lines are expanded before a source writes
        beneath = supplied - _names(own) - _names(op) - _names(managed)
        inherited |= {n: v for n, v in loader._listed_root_env(home, elsewhere=elsewhere).items() if n in beneath}
    return _Layers(inherited, own, op, _assignments(project), managed, fills, overrides, tuple(sorted(supplied)))


def _passes(layers: _Layers, last: _Receipt | None) -> frozenset[str]:
    """*last*'s ``passes`` and those of the lines now in the profile's own file, such as ``KEY=${KEY}``. What such a
    line set came from the launch environment, so there it is no copy of a line (:func:`_base`)."""
    reads = outside_env_reads(layers.own or [])
    return (last.passes if last else frozenset()) | {
        key for name, names in reads.items() if (key := process_env_key(name)) in names}


def _files(home: Path, project: Path | None, layers: _Layers) -> dict[Path, list | None]:
    return {path: file for path, file in ((home / ".env", layers.own), (home / ".op.env", layers.op),
                                          (project, layers.project)) if path is not None}


def _base(name: str, known: Collection[str], home: Path, layers: _Layers, last: _Receipt) -> str | None:
    """What *name* holds when no layer sets it: what this process was launched with, except a copy of a line since
    deleted, which a parent Hermes process loaded and handed down. *last* has the ``passes`` of *layers* too."""
    from hermes_cli import env_loader as loader

    current, record = os.environ.get(name), loader._DOTENV_PUBLISHED.get(name)
    launch = (loader._LAUNCH_ENVIRON or {}).get(name, loader._PROCESS_START_ENV.get(name))
    if is_global_env(name) and name not in known:  # PATH and the like: code of this process adds to them
        if record is not None and current == record[1]:
            return record[0]
        return launch if name in last.left else current
    if launch is None or not launch.strip():
        return launch
    if name in last.passes:
        return loader.cleaned_credential(name, launch)
    files = {**_files(home, last.project, layers), **({managed: layers.managed} if (managed := _managed_file()) else {})}
    carried = {raw for file in files.values() for n, raw in file or () if process_env_key(n) == name}
    carried.add(layers.inherited.get(name))
    seen = (loader._DOTENV_SEEN.get((loader._env_path_key(path), name), ())
            for path in (*files, home / loader._INHERITED_NOTES))
    gone = launch not in carried and any(launch.strip() in values for values in seen)
    return None if gone else loader.cleaned_credential(name, launch)


def _beneath(home: Path, last: _Receipt | None, elsewhere: bool) -> dict[str, _Beneath]:
    from hermes_cli import env_loader as loader

    if not (loader.get_secret_source_values(home) or any(_source_writes(home))):
        return {}
    last = last or _Receipt(None, None, {})
    layers, values = _read_layers(home, last.project, elsewhere), loader.get_secret_source_values(home)
    last = last._replace(passes=_passes(layers, last))
    writes, result = layers.fills | layers.overrides, {}
    for name in layers.supplied:
        base = launch = _base(name, layers.supplied, home, layers, last)
        if launch == layers.inherited.get(name):  # a parent's copy
            base = None
        result[name] = _Beneath(frozenset(v for v in (writes.get(name), values.get(name), launch) if v is not None),
                                layers.inherited.get(name, base), base)
    return result


def _named(layers: _Layers) -> set[str]:
    """The names *layers* may set. A launch-only name and a card's pin are never a file's to set."""
    from agent.delegation_context import given_with_the_card
    from hermes_cli.env_loader import _SPAWN_CREDENTIAL_KEYS

    names = _names(layers.own) | _names(layers.op) | _names(layers.project) | _names(layers.managed)
    names |= layers.inherited.keys() | layers.fills.keys() | layers.overrides.keys()
    return {name for name in names if not is_launch_only_env_key(name) and not given_with_the_card(name)
            and name not in _SPAWN_CREDENTIAL_KEYS}


def note_load(home: Path, project: Path | None, elsewhere: bool) -> None:
    """Record what the load of *home* that just ended read and left. A load never unsets a deleted line's value, so
    after a change it leaves the names unsettled and the next ``/reload`` settles them. *elsewhere* is the load's
    answer to ``_home_runs_elsewhere``."""
    key = hermes_home_key(home)
    last = _RECEIPTS.get(key)
    left = last.left if last else {}
    project = project or (last.project if last else None)
    if not listed_patterns(home, elsewhere):
        _RECEIPTS[key] = _Receipt(project, None, left, last.passes if last else frozenset(), _over(home))
        return
    _note_lines(home, project)
    layers = _read_layers(home, project, elsewhere)
    digests: tuple[str, ...] | None = _digests(layers)
    if last and (last.layers is None or any(
            old != new for field, old, new in zip(_Layers._fields, last.layers, digests)
            if field != "project" or last.project is not None)):  # the first load to name a project file changes none
        digests = None
    _RECEIPTS[key] = _Receipt(project, digests, {
        name: _digest(os.environ.get(name)) for name in left.keys() | _named(layers)}, _passes(layers, last), _over(home))


class Unlisted:
    """The profile lists no name: ``reload_env``'s own rules stand for every one."""

    names: Set[str] = frozenset()  # decided here, not by reload_env's own rules
    published: Set[str] = frozenset()  # those of them a file's value goes to

    def settle(self, staged: dict[str, str]) -> dict[str, str]:
        return staged

    def record(self, changed: int) -> int:
        return changed


class Replay(Unlisted):
    """What ``/reload`` makes of the names *home*'s layers set. :meth:`settle` puts them into a staged environment,
    :meth:`record` notes where each came from once that is published."""

    def __init__(self, home: Path, known: Collection[str]) -> None:
        from hermes_cli import env_loader as loader

        self._home, self._key = home, hermes_home_key(home)
        last = _RECEIPTS.get(self._key, _Receipt(None, None, {}))
        self._project, self._layers = last.project, _read_layers(home, last.project)
        self._files = _files(home, self._project, self._layers)
        self._last, self._changes = last._replace(passes=_passes(self._layers, last)), {}
        self.names, self.published = last.left.keys() | _named(self._layers), set()
        self._readable = True
        try:
            with loader.dotenv_publication_lock():
                fresh = self._compose(known)
                self._changes = {name: fresh[name] for name in self._unsettled(last)}
        except PermissionError:  # what the profile sets is not known: only what it inherited goes, as in a load
            self._readable = False
            loader.publish_inherited_env(home)
        self.published = {name for name, new in self._changes.items() if new.layer in ("file", "inherited")}

    def _unsettled(self, last: _Receipt) -> Set[str]:
        """The names to set again. With no file changed: those a line of the profile's own file or of the root's sets
        and code of this process has changed since. ``TERMINAL_CWD`` is the folder the CLI selected once it is not what
        a load set (``hermes_cli.cli_config_load``), so only the profile's own line takes it back."""
        from hermes_cli import env_loader as loader

        own = _names(self._layers.own)
        if last.layers == _digests(self._layers):
            return {name for name in self.names & (own | self._layers.inherited.keys())
                    if last.left.get(name) != _digest(os.environ.get(name))}
        cwd, record = os.environ.get("TERMINAL_CWD"), loader._DOTENV_PUBLISHED.get("TERMINAL_CWD")
        selected = cwd is not None and "TERMINAL_CWD" not in own and (record is None or record[1] != cwd)
        return self.names - {"TERMINAL_CWD"} if selected else self.names

    def _compose(self, known: Collection[str]) -> dict[str, _Set]:
        """The layers of ``load_hermes_dotenv`` in its order, over the environment without them."""
        from hermes_cli import env_loader as loader
        from hermes_cli.env_loader import cleaned_credential

        inherited, own, op, project, managed, fills, overrides, supplied = self._layers
        env = loader.dotenv_lookup_from(dict(os.environ), loader.dotenv_publication_record())
        bases = {name: _base(name, known, self._home, self._layers, self._last) for name in self.names}
        for name, base in bases.items():
            env.pop(name, None)
            if base is not None:
                env[name] = base
        origin: dict[str, str] = {}

        def put(values: Mapping[str, str | None], layer: str) -> None:
            for name, value in values.items():
                if value is not None and name in self.names:
                    env[name], origin[name] = cleaned_credential(name, value), layer

        def load(path: Path | None, file: list | None, *, override: bool) -> None:
            if path is not None and loader.dotenv_unreadable(path):
                raise PermissionError(path)
            values = loader._resolve_dotenv_assignments(file or [], env, override=override)
            keyed = [(process_env_key(name), value) for name, value in values.items()]
            put({n: v for n, v in keyed if override or n not in env}, "file")

        put(inherited, "inherited")
        load(self._home / ".env", own, override=True)
        if own is not None:
            for name in loader._PROFILE_MANAGED_ENV_KEYS - inherited.keys() - _names(own):
                env.pop(name, None)
        if not env.get("OP_SERVICE_ACCOUNT_TOKEN"):
            load(self._home / ".op.env", op, override=False)
        load(self._project, project, override=own is None)
        for name in supplied:  # an inherited value is below every source
            if name in origin and name in inherited and env[name] == inherited[name]:
                del env[name], origin[name]
                if (base := bases[name]) is not None and base != inherited[name]:
                    env[name] = base
        put({n: v for n, v in fills.items() if not env.get(n)}, "source")
        put(overrides, "source")
        bases |= {name: env[name] for name, layer in origin.items() if layer == "source"}  # what a pin is set over
        load(None, managed, override=True)
        put(refused_managed_pins(), "file")
        return {name: _Set(env.get(name), bases[name], origin.get(name, "launch")) for name in self.names}

    def settle(self, staged: dict[str, str]) -> dict[str, str]:
        """*staged* with this profile's names put in, over what ``reload_env`` made of its own file alone."""
        for name in self.names:
            value = self._changes[name].value if name in self._changes else os.environ.get(name)
            staged.pop(name, None)
            if value is not None:
                staged[name] = value
        return staged

    def record(self, changed: int) -> int:
        """Note the new origins the way a load does, for the next load, a routed child and the next ``/reload``. Passes
        on *changed*, ``/reload``'s count of changes."""
        from hermes_cli import env_loader as loader

        if not self._readable:
            return changed
        with loader.dotenv_publication_lock():
            load_pass = next(loader._DOTENV_PASSES)
            for name, (value, base, layer) in self._changes.items():
                loader._INHERITED_LIVE.pop(name, None)
                loader._DOTENV_PUBLISHED.pop(name, None)
                if layer == "launch" or value is None:
                    loader.restore_launch_claim(name)
                    continue
                if layer != "source":
                    loader._DOTENV_PUBLISHED[name] = (base, value, load_pass)
                if layer == "inherited":
                    loader._INHERITED_LIVE[name] = value
                    values = loader._INHERITED_SEEN.get(name, (set(), None))[0]
                    loader._INHERITED_SEEN[name] = (values | {value}, base)
                if value.strip():
                    loader._release_bridge_claim(name)
            loader._LOADED_DOTENV_KEYS.update(
                name for file in self._files.values() for name in _names(file) if name in self.names)
            pinned = _names(self._layers.managed) & self.names
            loader._MANAGED_DOTENV_KEYS.difference_update(  # a deleted pin is no policy for a routed child
                [name for name in loader._MANAGED_DOTENV_KEYS if process_env_key(name) in self.names - pinned])
            loader._MANAGED_DOTENV_KEYS.update(pinned)
            _RECEIPTS[self._key] = _Receipt(self._project, _digests(self._layers), {
                name: _digest(os.environ.get(name)) for name in self.names}, self._last.passes, _over(self._home))
        _note_lines(self._home, self._project)
        return changed


def _note_lines(home: Path, project: Path | None) -> None:
    """Remember what the files beside ``.env`` carry, whether or not a load took it, so :func:`_base` can tell a
    launch value from a deleted line's."""
    from hermes_cli.env_loader import note_dotenv_values

    for path in (home / ".env", home / ".op.env", project, _managed_file()):
        if path is not None:
            note_dotenv_values(path, load_env_file(path))


def replay(home: Path, known: Collection[str]) -> Unlisted:
    from hermes_cli.env_loader import publish_inherited_env

    if listed_patterns(home):
        return Replay(home, set(map(process_env_key, known)))
    publish_inherited_env(home)  # one that lists nothing any more gives back what it inherited
    return Unlisted()
