"""Whether the installed gateway service definition is this install's to rewrite.

Two questions, both answered from the installed file: did this CLI's generator write its shape at all
(``_service_definition_is_hermes_generated``), and does it start THIS install's launcher
(``_foreign_launcher``). A definition that fails either is foreign: the refresh and install paths leave it alone
unless the operator overrides (``_refuse_foreign_service_overwrite``).
"""
from __future__ import annotations

import ast
import json
import os
import plistlib
import re
import shlex
from pathlib import Path

from hermes_cli.bundled_app import PAYLOAD_DIR_NAME, same_appimage
from hermes_cli.gateway_launcher_viability import STORE_LAUNCHER_SUFFIX, service_launcher_scope

_FOREIGN_SERVICE_OVERWRITE_ENV = "HERMES_ALLOW_FOREIGN_SERVICE_OVERWRITE"


def _service_definition_is_hermes_generated(installed: str, kind: str) -> bool:
    """True when ``installed`` has the shape this CLI's generator writes.

    The generated launchd plist always runs ``/usr/bin/osascript`` as ``ProgramArguments[0]``
    (``launchd_program_arguments``); the generated systemd unit's ``ExecStart=`` is
    ``installation_command``: the ``.hermes/bin/hermes`` launcher that ``_prepare_service_launcher``
    publishes, or, on Nix/developer installs with no store Python, ``runtime_command``'s
    ``<python> -I -c "...import hermes_bootstrap..."``. A definition whose launcher is anything else
    (``venv/bin/python -m hermes_cli.main``, a checkout venv, an operator-hardened form) was written by
    someone other than this CLI. ``osascript`` runs any script, so a plist counts only when its script is a
    wrapper the generator has written and every command in it is a Hermes launcher. In both kinds the command
    must be the generated gateway run (``_is_generated_gateway_run``): a launcher also starts other things.
    """
    text = installed.lstrip("\ufeff")
    if kind == "launchd plist":
        # Parse, never regex: a commented-out <ProgramArguments> must not count, and launchd runs
        # `Program` (when present) instead of ProgramArguments[0]. Unparseable means not ours.
        try:
            data = plistlib.loads(text.encode("utf-8"))
        except Exception:
            return False
        if not isinstance(data, dict):
            return False
        args = data.get("ProgramArguments")
        program = data.get("Program", args[0] if isinstance(args, list) and args else None)
        if program != "/usr/bin/osascript" or not isinstance(args, list) or args[:1] != ["/usr/bin/osascript"]:
            return False
        try:
            commands = _service_commands(text, kind)
            return (all(_launcher_of(argv)[1] is not None for argv in commands)
                    and _is_generated_gateway_run(commands[0]))
        except _UNREADABLE:
            return False
    # systemd allows leading whitespace and whitespace around `=`.
    lines = re.findall(r"^[ \t]*ExecStart[ \t]*=[ \t]*(.*)$", text, flags=re.MULTILINE)
    if not lines:
        return False
    # Every ExecStart= must be ours: systemd runs them all (oneshot) or the last one wins (simple), and a
    # foreign line in either position means someone other than this CLI shaped the unit.
    for line in lines:
        # A quoted executable may contain spaces (a checkout under "/home/ace/Hermes Project/").
        argv = re.findall(r'"([^"]*)"|(\S+)', line)
        args = [quoted or bare for quoted, bare in argv]
        if not args:
            return False
        # systemd executable prefixes (`-`, `@`, `:`, `+`, `!`, `!!`) are not part of the path.
        args[0] = args[0].lstrip("-@:+!")
        if args[0].endswith(("/.hermes/bin/hermes", "/.hermes/bin/hermes.cmd")):
            continue
        if args[1:3] == ["-I", "-c"] and "import hermes_bootstrap" in " ".join(args[3:4]):
            continue
        return False
    try:
        return all(_is_generated_gateway_run(argv) for argv in _service_commands(text, kind))
    except _UNREADABLE:
        return False


# ``runtime_command``'s inline bootstrap names its checkout as a Python string literal.
_INLINE_ROOT = re.compile(r"""sys\.path\.insert\(0, ('(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")\)""")
# ... and ends by running its module.
_INLINE_MODULE = re.compile(r"""runpy\.run_module\(['"]([\w.]+)['"], run_name='__main__', alter_sys=True\)\Z""")
# The options the generator has written after ``gateway run``, in its order.
_GATEWAY_RUN_OPTIONS = ("--replace", "--external-supervisor")
# Every osascript wrapper ``launchd_program_arguments`` has written, as (osascript options, script before the
# shell command, script after it): JXA today, AppleScript before #123595. Both quote the command as JSON does.
_OSASCRIPT_WRAPPERS = (
    (["-l", "JavaScript", "-e"], 'ObjC.import("stdlib"); const status=$.system(',
     "); const signal=status & 127; "
     "$.exit(status === -1 ? 1 : signal === 0 ? (status >> 8) & 255 : 128 + signal);"),
    (["-e"], "do shell script ", ""),
)
# What reading a hand-edited definition back can raise.
_UNREADABLE = (ValueError, SyntaxError, TypeError, IndexError, AttributeError)


def _osascript_command(args: list[str]) -> list[str]:
    """The command inside the generated wrapper *args*. The whole script and the whole shell line must be the
    generator's: a comment, a second call or another shell operator could start something else."""
    for options, before, after in _OSASCRIPT_WRAPPERS:
        script = args[-1]
        if args[1:-1] != options or not (script.startswith(before) and script.endswith(after)):
            continue
        shell = json.loads(script[len(before):len(script) - len(after)])
        if not isinstance(shell, str):
            break
        words = shlex.split(shell)
        command, (out, err) = words[1:-4], (words[-3], words[-1])
        if command and shell == f"exec {shlex.join(command)} >> {shlex.quote(out)} 2>> {shlex.quote(err)}":
            return command
    raise ValueError("not the generated osascript wrapper")


def _service_commands(installed: str, kind: str) -> list[list[str]]:
    """The argv of every command a generated-shape definition starts; ``_UNREADABLE`` when one cannot be read."""
    if kind == "launchd plist":
        argv = _osascript_command(plistlib.loads(installed.encode("utf-8"))["ProgramArguments"])
        # The stderr-timestamp wrapper starts the command after ``--``: that one is the gateway.
        if "--" in argv and any("hermes_cli.stderr_timestamp" in part for part in argv[1:4]):
            return [argv, argv[argv.index("--") + 1:]]
        return [argv]
    commands = []
    for line in re.findall(r"^[ \t]*ExecStart[ \t]*=[ \t]*(.*)$", installed, flags=re.MULTILINE):
        argv = [part.replace("%%", "%").replace("$$", "$") for part in shlex.split(line)]  # undo _systemd_command
        program = argv[0].lstrip("-@:+!")
        # After an ``@`` prefix the next word is the process name, not an argument.
        commands.append([program, *argv[2 if "@" in argv[0][:-len(program)] else 1:]])
    return commands


def _entry_point(argv: list[str]) -> tuple[str, list[str]]:
    """``(the module a launcher's argv runs, that module's arguments)``."""
    if argv[1:3] == ["-I", "-c"]:
        module = _INLINE_MODULE.search(argv[3])
        if module is None:
            raise ValueError("not the generated inline bootstrap")
        return module[1], argv[4:]
    if argv[1:2] == ["--run-module" if Path(argv[0]).stem == "hermes" else "-m"]:
        return argv[2], argv[3:]
    return "hermes_cli.main", argv[1:]


def _is_generated_gateway_run(argv: list[str]) -> bool:
    """Whether *argv* runs exactly what the generator writes: ``[--profile NAME] gateway run [its options]``,
    on launchd behind the stderr-timestamp module. Any other entry point or argument is an operator's job."""
    module, args = _entry_point(argv)
    if module == "hermes_cli.stderr_timestamp" and args[:1] == ["--error-log"] and args[2:3] == ["--"]:
        module, args = _entry_point(args[3:])
    profile = args[:2] if args[:1] == ["--profile"] else []
    options = [option for option in _GATEWAY_RUN_OPTIONS if option in args]
    return module == "hermes_cli.main" and args == [*profile, "gateway", "run", *options]


def _launcher_of(argv: list[str]) -> tuple[str, Path | None]:
    """``(the path naming the install argv starts, its code root)``; the root is None when argv is not a
    launcher the generator writes. A macOS app's own launcher names its payload, the code root's parent."""
    program = Path(argv[0])
    if argv[0].endswith((STORE_LAUNCHER_SUFFIX, f"{STORE_LAUNCHER_SUFFIX}.cmd")):
        return argv[0], program.parents[2]
    if argv[0].endswith(f"/{PAYLOAD_DIR_NAME}/bin/hermes"):  # sealed_service_launcher
        return argv[0], program.parents[1]
    if argv[1:3] == ["-I", "-c"] and (inline := _INLINE_ROOT.search("".join(argv[3:4]))):
        root = ast.literal_eval(inline[1])
        return root, Path(root)
    if (argv[1:2] == ["-m"] and argv[2] in ("hermes_cli.main", "hermes_cli.stderr_timestamp")
            and program.parent.parent.name in ("venv", ".venv")):  # the pre-launcher generator
        return argv[0], program.parents[2]
    return argv[0], None


def _same_install(ours: Path, theirs: Path) -> bool:
    """Whether two resolved code roots are one install, also when *theirs* is an earlier build of it in a
    store that gives every update a new path: /nix/store, or the Linux AppImage payload copies."""
    if theirs == ours or (theirs.name == PAYLOAD_DIR_NAME and theirs == ours.parent):
        return True
    if Path("/nix/store") in ours.parents and Path("/nix/store") in theirs.parents:
        return True
    # <store>/<build>/agent-payload/<repo>
    builds = [root.parent.parent for root in (ours, theirs)
              if root.parent.name == PAYLOAD_DIR_NAME and root.parent.parent.parent.parts[-2:] == ("hermes", "bundles")]
    return len(builds) == 2 and builds[0].parent == builds[1].parent and same_appimage(*builds)


def _foreign_launcher(installed: str, kind: str, *, system: bool = False,
                      run_as_user: str | None = None) -> tuple[str, str] | None:
    """``(its launcher, this install's launcher)`` when a generated-shape definition starts another install,
    else None. Two installs can share one HERMES_HOME, so the home the definition pins does not tell them
    apart. The code root is compared, not the command: one install's command changes form across releases."""
    from hermes_cli._launchers import installation_command

    root = service_launcher_scope(system=system, run_as_user=run_as_user)[0]
    ours = root.resolve()
    try:
        launchers = [_launcher_of(argv) for argv in _service_commands(installed, kind)]
    except _UNREADABLE:
        launchers = [("(unreadable launcher)", None)]
    for shown, theirs in launchers:
        if theirs is None or not _same_install(ours, theirs.resolve()):
            return shown, _launcher_of(installation_command(root))[0]
    return None


def _foreign_service_overwrite_allowed(force: bool = False) -> bool:
    return force or os.environ.get(_FOREIGN_SERVICE_OVERWRITE_ENV, "").strip().lower() in ("1", "true", "yes")


def _service_definition_is_protected(existing_path: Path, kind: str) -> bool:
    """Silent twin of ``_refuse_foreign_service_overwrite``: True when a refresh of ``existing_path``
    is skipped on purpose (foreign or unreadable definition, no override), so callers can tell a
    deliberately preserved definition apart from a refresh that failed to reload."""
    if _foreign_service_overwrite_allowed():
        return False
    try:
        installed = existing_path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return not _service_definition_is_hermes_generated(installed, kind) or _foreign_launcher(installed, kind) is not None


def _protected_plist_report(plist_path: Path) -> str:
    """What ``gateway status`` says about a launchd plist this install leaves alone
    (``_service_definition_is_protected``): whose launcher it starts, and how to replace it."""
    from hermes_cli._launchers import installation_command
    from hermes_cli.gateway import _profile_arg
    from hermes_cli.gateway_migrate_backends_plan import pin_hermes_home
    from hermes_constants import account_default_hermes_home, get_default_hermes_root

    kind = "launchd plist"
    # Always name the profile: a bare command follows the sticky ``active_profile`` and could replace its plist.
    install = f"hermes {_profile_arg() or '--profile default'} gateway install"
    # A profile name is relative to its root, and a new shell starts from the account's own root.
    if (root := get_default_hermes_root()).resolve() != account_default_hermes_home().resolve():
        install = pin_hermes_home(root, install)
    leaves = (f"  This install leaves it alone. To replace it deliberately, run `{install}` with --force "
              f"or set {_FOREIGN_SERVICE_OVERWRITE_ENV}=1.")
    try:
        installed = plist_path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        return f"ℹ Service definition cannot be read ({exc.strerror or exc})\n{leaves}"
    if _service_definition_is_hermes_generated(installed, kind) and (foreign := _foreign_launcher(installed, kind)):
        what, (theirs, ours) = "starts another Hermes install", foreign
    else:
        what, theirs = "was edited by hand or written by another tool", _started_program(installed)
        ours = _launcher_of(installation_command(service_launcher_scope()[0]))[0]
    return f"ℹ Service definition {what}\n  It starts:    {theirs}\n  This install: {ours}\n{leaves}"


def _started_program(plist: str) -> str:
    """The launcher a hand-edited plist starts: the gateway inside the generated wrapper when that is still
    intact, else the program launchd runs."""
    try:
        data = plistlib.loads(plist.encode("utf-8"))
        program = str(data.get("Program") or data["ProgramArguments"][0])
    except Exception:  # health: allow BLE001 -- hand-edited XML: plistlib raises expat's errors and its own
        return "(unreadable launcher)"
    try:
        return _launcher_of(_service_commands(plist, "launchd plist")[-1])[0] if program == "/usr/bin/osascript" else program
    except _UNREADABLE:
        return program


def _refuse_foreign_service_overwrite(existing_path: Path, kind: str, *, force: bool = False, system: bool = False,
                                      run_as_user: str | None = None, force_unit_path: bool = False) -> bool:
    """Refuse to regenerate a gateway service definition this CLI did not write.

    Incident 2026-10-04 (two hosts, one morning): on a Linux box a kanban worker ran ``hermes gateway
    install`` with a scratch ``HERMES_HOME`` and rewrote the real user's hand-managed
    ``hermes-gateway.service``; on a Mac a backtick inside a double-quoted ``--handoff`` string made
    zsh run ``hermes gateway install``, which replaced an operator-hardened LaunchAgent (``venv/bin/python
    -m hermes_cli.main gateway run --replace``) with the generated ``osascript`` form. That form could
    not boot on that install, launchd crash-looped it ~40 times and the gateway was dead for 28 minutes.

    The generator cannot know it is overwriting a deliberately different definition, so the rule is:
    a definition whose launcher is not the one this CLI publishes is FOREIGN and is left alone unless the
    operator says otherwise (``--force`` or ``HERMES_ALLOW_FOREIGN_SERVICE_OVERWRITE=1``). Returns True
    when the write must be skipped.

    So is a generated definition that starts another install (2026-12-29: a desktop app's bundled agent,
    sharing ``~/.hermes`` with the installed runtime, moved the gateway onto itself). *system* and
    *run_as_user* say whose unit this is: a system unit's launcher lives under its account's home.
    *force_unit_path* (``install --force-unit-path``, the operator's explicit repoint) may move a generated
    definition between installs; a hand-managed one still needs ``--force``.
    """
    if _foreign_service_overwrite_allowed(force):
        return False
    try:
        installed = existing_path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return False
    except OSError as exc:
        # Ownership cannot be established, so the definition is not ours to replace.
        print(f"✗ Refusing to overwrite the gateway {kind} at {existing_path}: cannot read it ({exc}).")
        print(f"  To replace it deliberately, re-run with --force or set {_FOREIGN_SERVICE_OVERWRITE_ENV}=1.")
        return True
    if _service_definition_is_hermes_generated(installed, kind):
        foreign = None if force_unit_path else _foreign_launcher(
            installed, kind, system=system, run_as_user=run_as_user)
        if foreign is None:
            return False
        print(f"✗ Refusing to overwrite the gateway {kind} at {existing_path}: it starts another Hermes install.")
        print(f"  It starts:    {foreign[0]}")
        print(f"  This install: {foreign[1]}")
        print("  It stays as it is. To move the gateway to this install, run `hermes gateway install` "
              f"with --force or set {_FOREIGN_SERVICE_OVERWRITE_ENV}=1.")
        return True
    print(f"✗ Refusing to overwrite the gateway {kind} at {existing_path}: it was not generated by this CLI")
    print(
        "  (its launcher is not the one 'hermes gateway install' writes). A hand-managed or fleet-managed "
        "service definition stays as it is. To replace it deliberately, re-run with --force or set "
        f"{_FOREIGN_SERVICE_OVERWRITE_ENV}=1."
    )
    return True
