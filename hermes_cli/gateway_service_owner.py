"""Who may write, remove or operate a gateway service definition (systemd unit, launchd plist).

A service definition pins the ``HERMES_HOME`` its gateway runs with. Service names are derived from the
home (bare / profile name / path hash), and two homes can still resolve to the same name: a custom root's
``<root>/profiles/<name>`` takes the same ``hermes-gateway-<name>`` unit as ``~/.hermes/profiles/<name>``.
Every gateway boot refreshes "its" unit, so a scratch or E2E gateway started from such a home rewrote the
real install's unit to point at the scratch directory, and the real gateway failed on its next restart.

The rule: a definition that pins a home is written, removed or operated only by a process acting for that
home. ``hermes gateway install --force-unit-path`` is the explicit repoint.

Fork INVARIANT (t_8749a807) on top of it: a fresh install also needs a home that may own a host service
(inside the account's Hermes tree, a bare-name owner, or ``--force-unit-path``), and a kanban worker
(``HERMES_GATEWAY_INSTALL_DISABLED=1``) may neither write nor remove. ONE chokepoint enforces it for every
write and removal: :func:`assert_may_mutate`. Every writer and every remover (``systemd_install``,
``launchd_install``, ``refresh_*_if_needed``, the ``--replace`` drop-in retirement, ``*_uninstall``, the
launchd ``start`` self-heal, ``remove_legacy_hermes_units``, and both migration paths) calls it before any
filesystem or service-manager side effect, and before anything adopts the unit's own home into
``os.environ``. ``scripts/check_service_definition_writers.py`` proves by AST walk that no
``write_text``/``unlink`` of a definition is reached without it. The verbs that only OPERATE a definition
(start / stop / restart) use ``refuse_foreign_systemd_unit`` / ``refuse_foreign_launchd_plist``.
"""

from __future__ import annotations

import contextlib
import io
import os
import plistlib
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from xml.parsers.expat import ExpatError

# Top-level: the update's post-swap gateway resume must not import from the replaced tree.
from hermes_cli.gateway_launcher_viability import refuse_unbootable_launcher_write
from hermes_cli.gateway_service_writes import UNKNOWN_ACCOUNT, refuse_unknown_unit_account
from hermes_cli.gateway_systemd_unit_text import account_ids, installed_unit_account


# Set by the kanban dispatcher on every worker it spawns: a worker never writes the host's gateway
# service definitions, whatever its HERMES_HOME (a scratch E2E home included).
INSTALL_DISABLED_ENV = "HERMES_GATEWAY_INSTALL_DISABLED"


class ServiceMutationRefused(SystemExit):
    """A gateway service-definition write/remove the invariant forbids. ``SystemExit(1)`` so every CLI path
    that reaches a writer exits non-zero (a refusal that returned normally went on to START the other home's
    service); callers that must survive it (setup wizard, migration) catch it by name."""

    def __init__(self, reason: str):
        super().__init__(1)
        self.reason = reason

    def __str__(self) -> str:
        return self.reason


def _kill_switch_set() -> bool:
    return os.environ.get(INSTALL_DISABLED_ENV, "").strip().lower() in ("1", "true", "yes")


def service_writes_disabled(action: str) -> bool:
    """True (with the refusal printed) when this process may not touch gateway service definitions."""
    if not _kill_switch_set():
        return False
    print(f"✗ Refusing to {action}: {INSTALL_DISABLED_ENV}=1 (set for kanban workers).")
    print("  Gateway services are installed by an operator from a normal shell, never from a worker.")
    return True


def pinned_home(definition_path: Path) -> str | None:
    """``HERMES_HOME`` pinned by the systemd unit or launchd plist at *definition_path*, or None."""
    if definition_path.suffix == ".plist":
        try:
            with definition_path.open("rb") as fh:
                data = plistlib.load(fh)
        except (OSError, ValueError, ExpatError):  # unreadable / not a plist: pins nobody
            return None
        env = data.get("EnvironmentVariables") if isinstance(data, dict) else None
        value = env.get("HERMES_HOME") if isinstance(env, dict) else None
        return (str(value).strip() or None) if value is not None else None
    from hermes_cli import gateway as gw
    return gw._hermes_home_pinned_by_unit(definition_path)


def _resolve(raw: str | Path) -> Path | None:
    try:
        return Path(raw).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def service_home_for_unit(unit_path: Path, system: bool) -> Path:
    """The ``HERMES_HOME`` this process acts for when it writes the systemd unit at *unit_path*.

    User scope: its own home. System scope: an explicit ``HERMES_HOME`` remapped to the unit's ``User=``
    account the way ``generate_systemd_unit`` pins it; with none (``sudo`` strips it, HOME=/root), the
    unit's own pinned home, which is the only thing naming the install being operated on. Pure: it never
    adopts the unit's home into ``os.environ``, so a check on this value compares caller and unit.
    """
    from hermes_cli import gateway as gw

    if not system:
        return gw.get_hermes_home()
    if not os.environ.get("HERMES_HOME", "").strip():
        pinned = pinned_home(unit_path) if unit_path.exists() else None
        return Path(pinned).expanduser() if pinned else gw.get_hermes_home()
    user = gw._read_systemd_user_from_unit(unit_path)
    if not user:
        return gw.get_hermes_home()
    try:
        home_dir = gw._system_service_identity(run_as_user=user)[2]
    except ValueError:  # unknown User=: generate_systemd_unit refuses the same way
        return gw.get_hermes_home()
    return Path(gw._hermes_home_for_target_user(home_dir))


def caller_home() -> Path:
    """The home THIS process acts for: its explicit ``HERMES_HOME`` / profile override, else its native default.

    Read before anything adopts a unit's own home into ``os.environ`` (``_sync_hermes_home_from_systemd_unit``):
    an ownership check that ran after that adoption compared the unit with itself.
    """
    from hermes_cli import gateway as gw
    return Path(gw.get_hermes_home())


def foreign_pinned_home(definition_path: Path, home: Path) -> str | None:
    """The ``HERMES_HOME`` the definition at *definition_path* pins when that is not *home*, else None.

    A definition with no pinned home (hand-written, pre-pinning) is not claimed by anyone else.
    """
    raw = pinned_home(definition_path)
    if raw is None or _resolve(raw) == _resolve(home):
        return None
    return raw


def definition_belongs_to_home(definition_path: Path, home: Path, action: str) -> bool:
    """False (with guidance printed) when the existing definition pins a ``HERMES_HOME`` other than *home*.

    A missing definition, or one that pins no home (hand-written, pre-pinning), belongs to nobody else.
    """
    raw = foreign_pinned_home(definition_path, home) if definition_path.exists() else None
    if raw is None:
        return True
    print(f"✗ Refusing to {action} {definition_path}: it runs HERMES_HOME={raw}, "
          f"but this process has HERMES_HOME={home}.")
    print("  That file is another install's gateway. Use that install, or pass --force-unit-path")
    print("  to `hermes gateway install` if you really mean to repoint it at this home.")
    return False


def unit_home_for_caller(unit_path: Path, system: bool, run_as_user: str | None = None) -> Path:
    """The home this process would pin in the systemd unit at *unit_path* (``run_as_user``'s for an explicit
    ``--system --run-as-user`` install)."""
    from hermes_cli import gateway as gw

    if system and run_as_user:
        try:
            return Path(gw._hermes_home_for_target_user(gw._system_service_identity(run_as_user)[2]))
        except ValueError:
            pass  # unknown account: generate_systemd_unit refuses it later with the real error
    return service_home_for_unit(unit_path, system)


def unit_belongs_to_caller(unit_path: Path, system: bool, action: str, run_as_user: str | None = None) -> bool:
    """``definition_belongs_to_home`` for the systemd unit at *unit_path*, judged against the home this
    process would pin there."""
    from hermes_cli import gateway as gw

    belongs = definition_belongs_to_home(unit_path, unit_home_for_caller(unit_path, system, run_as_user), action)
    if belongs and system and action == "rewrite" and refuse_unknown_unit_account(unit_path):
        # Not rewritten, but still the unit this command acts on: the PID and restart settings read
        # next are its home's (as systemd_unit_is_current would adopt it), not this process's.
        gw._sync_hermes_home_from_systemd_unit(system=system)
        return False
    return belongs


def _installed_definition_pins(home: Path) -> bool:
    """True when a gateway definition already installed at this home's service path pins *home* itself.

    Mere existence is not ownership: a same-named definition can belong to another home (the collision
    these guards exist for), so only a definition whose pinned ``HERMES_HOME`` is *home* counts.
    """
    from hermes_cli import gateway as gw

    paths = [gw.get_systemd_unit_path(system=False), gw.get_systemd_unit_path(system=True)]
    if gw.is_macos():
        paths.append(gw.get_launchd_plist_path())
    for path in paths:
        raw = pinned_home(path) if path.exists() else None
        if raw is not None and _resolve(raw) == home:
            return True
    return False


def home_may_install_service(home: Path) -> bool:
    """True for a home that may own a host gateway service: the account's Hermes tree (default root and
    ``profiles/<name>``), any bare-name owner (native default, sudo invoker's, the home the installed bare
    unit pins), or a home whose installed definition already pins it (a re-install of its own unit)."""
    from hermes_cli import gateway as gw

    resolved = _resolve(home)
    if resolved is None:
        return False
    # Platform-native default root(s): ~/.hermes, plus the sudo invoker's under sudo.
    if any(resolved == root or root in resolved.parents for root in gw._native_service_homes()):
        return True
    return gw._home_owns_bare_service_name(resolved) or _installed_definition_pins(resolved)


def refuse_foreign_home_install(home: Path, force_unit_path: bool) -> bool:
    """True (with guidance printed) when ``gateway install`` must not register a service for *home*."""
    if force_unit_path or home_may_install_service(home):
        return False
    print(f"✗ Refusing to install a gateway service for HERMES_HOME={home}.")
    print("  It is outside this account's Hermes tree and is not a registered profile, so it looks like")
    print("  a scratch / test / E2E home. A service installed for it would outlive the run and restart a")
    print("  gateway on this host forever. Run that gateway in the foreground (`hermes gateway run`),")
    print("  or pass --force-unit-path if this custom home really is meant to own a host service.")
    return True


def mutation_blocker(
    definition_path: Path, action: str, home: Path, *, install: bool = False, force_unit_path: bool = False,
    admit_home: Path | None = None, quiet: bool = False,
) -> str | None:
    """The reason the invariant forbids *action* on *definition_path* for *home*, or None when it is allowed.

    * kill switch (``HERMES_GATEWAY_INSTALL_DISABLED``): everything is refused, writes and removals alike;
    * an existing definition pinning another home than *home* (the home the definition will carry):
      refused unless *force_unit_path* (an explicit repoint);
    * *install* (a definition will be created or repointed): *admit_home* (default *home*; for a
      ``--system --run-as-user`` install the CALLER's home, since the pinned one is remapped to the service
      user) must be admitted (:func:`home_may_install_service`) or *force_unit_path* given.
    A definition that does not exist, or pins no home, is nobody else's. Pure: no side effects.
    """
    if _kill_switch_set():
        if not quiet:
            service_writes_disabled(action)
        return f"{INSTALL_DISABLED_ENV}=1 (kanban worker): may not {action}"
    # Decided through definition_belongs_to_home / home_may_install_service (the test seams), not around them.
    sink = contextlib.redirect_stdout(io.StringIO()) if quiet else contextlib.nullcontext()
    with sink:
        if not force_unit_path and definition_path.exists() and not definition_belongs_to_home(
                definition_path, home, action):
            return (f"{definition_path} runs HERMES_HOME={pinned_home(definition_path)}, "
                    f"this process has HERMES_HOME={home}")
        admit = home if admit_home is None else admit_home
        if install and not force_unit_path and refuse_foreign_home_install(admit, False):
            return f"HERMES_HOME={admit} is outside this account's Hermes tree and not a registered profile"
    return None


def assert_may_mutate(
    definition_path: Path, action: str, home: Path | None = None, *, install: bool = False,
    force_unit_path: bool = False, admit_home: Path | None = None,
) -> Path:
    """THE chokepoint. Raise :class:`ServiceMutationRefused` unless *home* (default: :func:`caller_home`)
    may perform *action* on the service definition at *definition_path*. Returns the home it checked, so a
    writer keeps using the caller's home rather than one a later sync adopts. No side effects."""
    home = caller_home() if home is None else home
    reason = mutation_blocker(definition_path, action, home, install=install, force_unit_path=force_unit_path,
                              admit_home=admit_home)
    if reason is not None:
        raise ServiceMutationRefused(reason)
    return home


def foreign_systemd_unit_home(system: bool) -> str | None:
    """``HERMES_HOME`` of the unit at this scope when it belongs to ANOTHER install, else None.

    A throwaway ``HOME`` used to resolve the bare ``hermes-gateway`` name (its ``.hermes`` looked native) and
    reach the account's real unit — user scope through the account-anchored unit dir, system scope
    because system units are global. Naming now follows the account home, but two homes can still share
    a name (a custom root's ``profiles/<name>``, a pre-pinning unit), so every systemd verb asks this.
    ``_sync_hermes_home_from_systemd_unit`` would adopt the unit's home and ``stop``/``restart`` would take
    the live gateway down, so it must be evaluated BEFORE that sync.

    Foreign means: the unit pins a home, it differs from this process's home, and this process's home
    is not the account's own default root. The last clause keeps the ``sudo`` remap (#108674): root's
    default home operating a unit that pins the invoking user's home is the operator, not a stranger.
    """
    from hermes_cli import gateway as gw
    unit_home = gw._hermes_home_pinned_by_unit(gw.get_systemd_unit_path(system=system))
    if not unit_home:
        return None
    try:
        unit = Path(unit_home).expanduser().resolve()
        mine = gw.get_hermes_home().resolve()
    except OSError:
        return None
    if unit == mine:
        return None
    from hermes_constants import account_default_hermes_home
    if mine == account_default_hermes_home().resolve():
        return None
    return unit_home


@dataclass
class _ServiceOperation:
    """What one service command learned adopting system units' homes (``service_operation``)."""
    caller_env: str | None  # HERMES_HOME as the operation opened (None: unset), put back at its end if it adopted
    adopted: bool = False  # True once any sync adopted a unit home during this operation
    # A noted unit home (``_home_key``, and its referent then) -> (its account or None, that referent)
    unit_homes: dict[str, tuple[str | None, str]] = field(default_factory=dict)
    unit_replies: dict[str, dict[str, str]] = field(default_factory=dict)  # service name -> User/DynamicUser
    noted: set[str] = field(default_factory=set)  # ``skips_write`` notes already printed


_operation: ContextVar[_ServiceOperation | None] = ContextVar("gateway_service_operation", default=None)


@contextmanager
def service_operation():
    """Scope of one service command (the ``gateway`` dispatcher, its install/uninstall choice wrapper,
    and each systemd verb, so a direct caller such as the setup wizard gets one too). Adoption facts
    live here and end with it, so a later command, or another profile's, starts clean; so does the
    adoption itself: ``HERMES_HOME`` goes back to the caller's value, and code after the service call
    (the wizard's config save) runs for the caller's home. Re-entering an open operation keeps it: the
    wrapper's post-uninstall choice must see what the uninstall adopted. Usable as a decorator.

    The value put back is the one the outermost operation opened with, not the one the first adoption
    replaced: ``--all`` adopts inside its temporary host scope, whose own restore must stand. The
    restore is process-wide (``os.environ``), so it serves synchronous callers only."""
    if _operation.get() is not None:
        yield
        return
    operation = _ServiceOperation(caller_env=os.environ.get("HERMES_HOME"))
    token = _operation.set(operation)
    try:
        yield
    finally:
        _operation.reset(token)
        if operation.adopted:
            if operation.caller_env is None:
                os.environ.pop("HERMES_HOME", None)
            else:
                os.environ["HERMES_HOME"] = operation.caller_env


@contextmanager
def separate_service_operations():
    """Run a block whose service calls each end their own ``service_operation``, even inside an open one.
    For an interactive flow (the gateway setup wizard) that reads and saves its own home between
    service calls: each call puts ``HERMES_HOME`` back as it returns, not when the dispatcher's
    operation ends. Usable as a decorator."""
    token = _operation.set(None)
    try:
        yield
    finally:
        _operation.reset(token)


def note_adopted_system_home(unit_home: str) -> None:
    """Record whether *unit_home*, the system unit's ``HERMES_HOME`` this process is about to run with
    (``_sync_hermes_home_from_systemd_unit``, before it switches ``os.environ``), belongs to another account.

    A system verb adopts that home so status/PID reads find the right gateway. A ``load_config`` /
    ``save_config`` there would then have this account (root under ``sudo``) back up the service
    account's config and build its home skeleton. The unit's account is compared by uid (a name
    that resolves to no account here is another account); when the unit names none, the home counts
    as another account's unless it is the ``HERMES_HOME`` the operation opened with (not an adopted
    home, nor the host scope a ``--all`` verb sets later) or this account's own default home
    (``_unit_account``). Config loads, diagnostics and writes all go by this one decision.
    Outside a ``service_operation`` nothing is recorded.
    """
    operation = _operation.get()
    if operation is not None:
        operation.adopted = True
        note_system_unit_home(unit_home)


def note_system_unit_home(unit_home: str | Path) -> None:
    """``note_adopted_system_home``'s account decision for the system unit's pinned *unit_home*, without
    adopting it: a step that reads that home before the systemd verb adopts it (the live-work preflight)
    then sees whose it is through ``foreign_service_home_account``."""
    from hermes_constants import account_default_hermes_home
    operation = _operation.get()
    if operation is None:
        return
    from hermes_cli import gateway as gw
    prior_home = (operation.caller_env or "").strip()
    home = Path(unit_home).expanduser().resolve()
    own = {account_default_hermes_home().resolve()}
    if prior_home:
        own.add(Path(prior_home).expanduser().resolve())
    if (service := gw.get_service_name()) not in operation.unit_replies:  # one query per unit
        operation.unit_replies[service] = gw._systemctl_show(("User", "DynamicUser"), system=True)
    account = _unit_account(operation.unit_replies[service], home in own)
    # The spelling every consumer derives and the referent now. Within an operation a record only moves
    # toward refusal: a foreign one stays, and an own one seen again elsewhere is no longer confirmed.
    keys = (_home_key(unit_home), str(home))
    records = [operation.unit_homes.get(key) for key in keys]
    moved = any(record and record[1] != str(home) for record in records)
    account = (next((record[0] for record in records if record and record[0]), None) or account
               or (UNKNOWN_ACCOUNT if moved else None))
    for key, record in zip(keys, records):
        operation.unit_homes[key] = (account, record[1] if record else str(home))


def _home_key(home: str | Path) -> str:
    """*home* as ``get_hermes_home`` spells it, made lexical-canonical without touching the filesystem."""
    return os.path.normpath(os.path.expanduser(os.path.expandvars(str(home))))


def _unit_account(shown: dict[str, str], own_home: bool) -> str | None:
    """The account a system unit's home belongs to, None when it is this process's: the uid systemd runs
    the unit as (*shown*: drop-ins included; an empty ``User=`` is root) is this one. Without that
    complete answer (``User`` and ``DynamicUser=no``) only *own_home* is this process's: a drop-in may
    name any account."""
    import pwd  # windows-footgun: ok — system units are Linux systemd only
    user = shown.get("User")
    if user is None or shown.get("DynamicUser") != "no":
        return None if own_home else UNKNOWN_ACCOUNT
    try:
        uid = (int(user) if user.isdigit() else pwd.getpwnam(user).pw_uid) if user else 0  # windows-footgun: ok
    except KeyError:
        return user
    return None if uid == os.geteuid() else user or "root"  # windows-footgun: ok — systemd only


def adopted_foreign_service_account() -> str | None:
    """The account whose system unit's home this operation adopted, when that home is the active one
    and the account is not this process's; else None. Steps that load or save config skip then."""
    from hermes_constants import get_hermes_home
    return foreign_service_home_account(get_hermes_home())


def foreign_service_home_account(home: str | Path) -> str | None:
    """``adopted_foreign_service_account`` for *home* instead of the active home."""
    return _home_decision(home)[1]


def _home_decision(home: str | Path) -> tuple[bool, str | None]:
    """(whether this operation judged *home*, ``foreign_service_home_account``'s answer for it)."""
    operation = _operation.get()
    if operation is None or not str(home):
        return False, None
    referent = str(Path(home).resolve())
    record = operation.unit_homes.get(_home_key(home)) or operation.unit_homes.get(referent)
    if record is None:
        return False, None
    # A link moved since the home was judged this process's is not judged again: fail closed.
    return True, record[0] or (UNKNOWN_ACCOUNT if referent != record[1] else None)


def reads_local_config_only(home: str | Path, uid: int | None) -> bool:
    """Whether a config read for the service home *home*, run by the account *uid* (None: this process's),
    must take the file on disk instead of the selected config backend: true for another account's home,
    where the backend's client could lock or refresh credentials in it. For the installed unit's own
    ``User=`` the operation's decision for the home counts (systemd's effective account, drop-ins
    included); any other *uid* (a new or repointed unit) is compared with this process's."""
    judged, account = _home_decision(home)
    if account is not None:
        return True
    if uid is None or uid == os.geteuid():  # windows-footgun: ok — systemd only
        return False
    return not (judged and uid == _installed_unit_uid())


def _installed_unit_uid() -> int | None:
    """The uid of the installed system unit's account (``account_ids``: a numeric ``User=`` is that uid; no
    group lookup); None when it names no account that exists here (a replacement is then a new unit)."""
    from hermes_cli import gateway as gw
    account = installed_unit_account(gw.get_systemd_unit_path(system=True))
    ids = account_ids(account) if account is not None else None
    return None if ids is None else ids[1]


def watchdog_setting(home: str | Path, uid: int | None, load_gateway_config):
    """``systemd_watchdog_seconds`` for the unit of the service home *home* run by *uid*. This account's
    active home goes through *load_gateway_config*, as the runner does: it sends READY=1 only when its own
    value is positive, so a unit made Type=notify by any other reading would never become ready. Any other
    home is read without writing there (``read_systemd_watchdog_setting``; its config.yaml on disk when it
    is another account's, ``reads_local_config_only``)."""
    from gateway.config_loader import read_systemd_watchdog_setting
    from hermes_constants import get_hermes_home
    local_only = reads_local_config_only(home, uid)
    if local_only or Path(home).resolve() != get_hermes_home().resolve():
        return read_systemd_watchdog_setting(Path(home), local_file=local_only)
    return load_gateway_config().systemd_watchdog_seconds


def timeout_config(read_raw_config) -> dict:
    """``gateway_service_writes.timeout_config`` (kept for callers of this release's predecessor)."""
    from hermes_cli.gateway_service_writes import timeout_config as read
    return read(read_raw_config)


def api_server_config(load_gateway_config):
    """``gateway_service_writes.api_server_config`` (kept for callers of this release's predecessor)."""
    from hermes_cli.gateway_service_writes import api_server_config as read
    return read(load_gateway_config)


def refuse_foreign_systemd_unit(action: str, system: bool) -> None:
    """Exit non-zero instead of operating another install's unit (see ``foreign_systemd_unit_home``)."""
    from hermes_cli import gateway as gw
    unit_home = foreign_systemd_unit_home(system)
    if unit_home is None:
        return
    gw.print_error(
        f"Refusing to {action} {gw.get_service_name()}: that {gw._service_scope_label(system)} unit runs "
        f"HERMES_HOME={unit_home}, but this process has HERMES_HOME={gw.get_hermes_home()}.\n"
        f"It belongs to another Hermes install. Run this from that install's HERMES_HOME."
    )
    sys.exit(1)


def refuse_foreign_launchd_plist(verb: str) -> None:
    """The launchd half of ``refuse_foreign_systemd_unit``: exit 1 rather than start/stop/restart/remove a
    LaunchAgent pinning another HERMES_HOME. (Windows task names derive from LOCALAPPDATA, not HOME.)"""
    from hermes_cli import gateway as gw
    if not definition_belongs_to_home(gw.get_launchd_plist_path(), gw.get_hermes_home(), verb):
        sys.exit(1)


def service_definition_homes(definition: str) -> list[str]:
    """Every HERMES_HOME a gateway service definition sets: systemd ``Environment=``, launchd
    ``EnvironmentVariables``, the Windows ``gateway.cmd`` ``set`` line and the ``gateway.vbs`` env item."""
    import re
    homes = re.findall(r'HERMES_HOME=([^"\r\n]+)', definition)
    homes += re.findall(r"<key>HERMES_HOME</key>\s*<string>(.*?)</string>", definition, flags=re.DOTALL)
    homes += re.findall(r'Item\("HERMES_HOME"\)\s*=\s*"([^"\r\n]+)"', definition)
    return homes


def service_definition_launchers(definition: str) -> list[str]:
    """The scripts a definition starts, by their quoted absolute paths. The Windows Startup-folder
    fallback and a Scheduled Task's action name no home: they start the home's ``gateway.vbs``, which does."""
    import re
    found = re.findall(r'"((?:[A-Za-z]:[\\/]|\\\\|/)[^"\r\n]*\.(?:vbs|cmd))"', definition, flags=re.IGNORECASE)
    return list(dict.fromkeys(found))


def temp_home_in_service_definition(definition: str) -> str | None:
    """Temp-dir HERMES_HOME baked into a systemd unit / launchd plist, or None. A temp home means a
    test/E2E harness generated it; installing it leaves the gateway "running" but deaf to every platform."""
    import tempfile
    candidates = service_definition_homes(definition)
    temp_roots = {
        Path(tempfile.gettempdir()).resolve(),
        Path("/tmp"), Path("/var/tmp"), Path("/private/tmp"), Path("/private/var/tmp"),  # no-tmp: ok — detects a temp HERMES_HOME in service definitions
    }
    for raw in candidates:
        try:
            resolved = Path(raw.strip().strip('"')).resolve()
        except (OSError, ValueError):
            continue
        if any(resolved == root or root in resolved.parents for root in temp_roots):
            return raw.strip()
    return None


def refuse_service_write(definition: str, kind: str, *, system: bool = False, run_as_user: str | None = None) -> bool:
    """Every writer's last gate before it publishes a launcher and writes *definition*: refuse a temp
    HERMES_HOME, or a launcher that would exit at start (the installed definition is kept)."""
    return (refuse_temp_home_service_write(definition, kind)
            or refuse_unbootable_launcher_write(definition, kind, system=system, run_as_user=run_as_user))


def refuse_temp_home_service_write(definition: str, kind: str) -> bool:
    """Refuse (with guidance) when a service definition carries a temp HERMES_HOME."""
    temp_home = temp_home_in_service_definition(definition)
    if temp_home is None:
        return False
    print(f"✗ Refusing to write the gateway {kind}: HERMES_HOME resolves to a temporary directory ({temp_home}).")
    print(
        "  This usually means a test/E2E environment exported HERMES_HOME. "
        "Unset it (or run from a clean shell) and retry."
    )
    return True
