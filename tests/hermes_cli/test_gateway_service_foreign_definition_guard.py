"""`hermes gateway install` / the refresh-on-start path must not overwrite a gateway service
definition this CLI did not generate.

Incident 2026-10-04, two hosts in one morning:
* Linux: a worker ran `hermes gateway install` with a scratch HERMES_HOME and rewrote the real user's
  hand-managed `hermes-gateway.service` (ExecStart on a checkout venv).
* macOS: a backtick inside a double-quoted `--handoff "..."` string made zsh run `hermes gateway
  install`, which replaced an operator-hardened LaunchAgent (`venv/bin/python -m hermes_cli.main
  gateway run --replace`) with the generated `osascript` form. That form could not boot on that
  install; launchd crash-looped it ~40x and the gateway was dead for 28 minutes.

Rule under test: a definition whose launcher is not the one the generator writes is FOREIGN and is
left untouched by `refresh_*_if_needed` and by `install` without `--force` /
HERMES_ALLOW_FOREIGN_SERVICE_OVERWRITE=1. A generated definition is refreshed/reinstalled as before.

A generated definition that starts ANOTHER install is foreign too. Incident 2026-12-29: a desktop app's
bundled agent shared ``~/.hermes`` with the installed runtime, saw a "stale" gateway, and its restart
rewrote the LaunchAgent to start itself.
"""
import json
import plistlib
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import hermes_cli.gateway as gateway_cli
from hermes_cli import gateway_service_launcher
from hermes_cli._launchers import runtime_command
from hermes_cli.gateway_launchd import launchd_program_arguments

LABEL = "ai.hermes.gateway"
DOMAIN = "gui/501"

FLEET_PLIST = f"""<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
  <key>Label</key><string>{LABEL}</string>
  <key>ProgramArguments</key><array>
    <string>/Users/x/.hermes/runtime/hermes-agent/venv/bin/python</string>
    <string>-m</string><string>hermes_cli.main</string>
    <string>gateway</string><string>run</string><string>--replace</string>
  </array>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
</dict></plist>
"""

GENERATED_PLIST = plistlib.dumps({"Label": LABEL, "ProgramArguments": launchd_program_arguments(
    ["/Users/x/.hermes/.hermes/bin/hermes", "gateway", "run"], Path("/l/gateway.log"), Path("/l/gateway.error.log"),
)}).decode()

CHECKOUT_UNIT = """[Unit]
Description=Hermes Gateway
[Service]
Environment="HERMES_HOME=/home/someone/.hermes"
ExecStart="/home/someone/.hermes/hermes-agent/venv/bin/python" "-m" "hermes_cli.main" "gateway" "run"
"""

GENERATED_UNIT = """[Unit]
Description=Hermes Gateway
[Service]
Environment="HERMES_HOME=/home/someone/.hermes"
ExecStart="/home/someone/.hermes/.hermes/bin/hermes" "gateway" "run"
"""

# Nix/developer installs (no store Python): installation_command falls back to runtime_command.
DEV_GENERATED_UNIT = """[Unit]
Description=Hermes Gateway
[Service]
ExecStart="/home/someone/src/hermes-agent/venv/bin/python" "-I" "-c" "import os, sys, runpy; sys.path.insert(0, '/home/someone/src/hermes-agent'); import hermes_bootstrap; runpy.run_module('hermes_cli.main', run_name='__main__', alter_sys=True)" "gateway" "run"
"""

# The install each generated fixture above starts.
MAC_ROOT, LINUX_ROOT, DEV_ROOT = Path("/Users/x/.hermes"), Path("/home/someone/.hermes"), Path("/home/someone/src/hermes-agent")


# ---------------------------------------------------------------- predicate
@pytest.mark.parametrize(
    "text, kind, generated",
    [
        (FLEET_PLIST, "launchd plist", False),
        (GENERATED_PLIST, "launchd plist", True),
        ("\ufeff" + GENERATED_PLIST, "launchd plist", True),
        (CHECKOUT_UNIT, "systemd unit", False),
        (GENERATED_UNIT, "systemd unit", True),
        (DEV_GENERATED_UNIT, "systemd unit", True),
        # A quoted interpreter path with a space is still the generator's runtime_command shape.
        (DEV_GENERATED_UNIT.replace("/home/someone/src/", "/home/someone/Hermes Project/"), "systemd unit", True),
        (GENERATED_UNIT.replace("/home/someone/", "/home/some one/"), "systemd unit", True),
        (CHECKOUT_UNIT.replace('"-m"', '"-I" "-c" "import os"'), "systemd unit", False),
        ("[Service]\nExecStart=/home/someone/.hermes/.hermes/bin/hermes gateway run\n", "systemd unit", True),
        ("not a service definition at all", "systemd unit", False),
        # systemd executable prefixes are not part of the path
        ("[Service]\nExecStart=-/home/someone/.hermes/bin/hermes gateway run\n", "systemd unit", True),
        ("[Service]\nExecStart=@/home/someone/.hermes/bin/hermes hermes gateway run\n", "systemd unit", True),
        # several ExecStart= lines: every one must be ours
        ("[Service]\nExecStart=/home/someone/.hermes/bin/hermes gateway run\nExecStart=/usr/bin/true\n", "systemd unit", False),
        ("[Service]\nExecStart=/usr/bin/true\nExecStart=/home/someone/.hermes/bin/hermes gateway run\n", "systemd unit", False),
        ("not a service definition at all", "launchd plist", False),
        # launchd runs `Program` instead of ProgramArguments[0]: a wrapper there is foreign
        (GENERATED_PLIST.replace("<key>ProgramArguments</key>", "<key>Program</key><string>/usr/local/bin/wrap</string><key>ProgramArguments</key>"), "launchd plist", False),
        (GENERATED_PLIST.replace("<key>ProgramArguments</key>", "<key>Program</key><string>/usr/bin/osascript</string><key>ProgramArguments</key>"), "launchd plist", True),
        # a commented-out generated block does not make the active (foreign) ProgramArguments ours
        (FLEET_PLIST.replace("<key>ProgramArguments</key>", "<!-- <key>ProgramArguments</key><array><string>/usr/bin/osascript</string></array> --><key>ProgramArguments</key>", 1), "launchd plist", False),
        # systemd accepts whitespace before the key and around `=`
        ("[Service]\nExecStart=/home/someone/.hermes/bin/hermes gateway run\n  ExecStart =\n ExecStart = /srv/venv/bin/python -m hermes_cli.main\n", "systemd unit", False),
        ("[Service]\n  ExecStart = /home/someone/.hermes/bin/hermes gateway run\n", "systemd unit", True),
    ],
)
def test_generated_shape_predicate(text, kind, generated):
    assert gateway_cli._service_definition_is_hermes_generated(text, kind) is generated


def test_refuse_reads_the_installed_file_not_the_generated_one(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv(gateway_cli._FOREIGN_SERVICE_OVERWRITE_ENV, raising=False)
    monkeypatch.setattr(gateway_cli, "PROJECT_ROOT", MAC_ROOT)
    p = tmp_path / f"{LABEL}.plist"
    p.write_text(FLEET_PLIST, encoding="utf-8")
    assert gateway_cli._refuse_foreign_service_overwrite(p, "launchd plist") is True
    out = capsys.readouterr().out
    assert "not generated by this CLI" in out and "--force" in out and gateway_cli._FOREIGN_SERVICE_OVERWRITE_ENV in out
    p.write_text(GENERATED_PLIST, encoding="utf-8")
    assert gateway_cli._refuse_foreign_service_overwrite(p, "launchd plist") is False
    assert gateway_cli._refuse_foreign_service_overwrite(tmp_path / "missing.plist", "launchd plist") is False


@pytest.mark.platforms("posix")
def test_unreadable_definition_is_refused_not_overwritten(tmp_path, capsys, monkeypatch):
    """Ownership cannot be established for a definition we cannot read, so it is left alone."""
    import os

    if os.geteuid() == 0:
        pytest.skip("root reads any file")
    monkeypatch.delenv(gateway_cli._FOREIGN_SERVICE_OVERWRITE_ENV, raising=False)
    p = tmp_path / "hermes-gateway.service"
    p.write_text(CHECKOUT_UNIT, encoding="utf-8")
    p.chmod(0o200)
    try:
        assert gateway_cli._refuse_foreign_service_overwrite(p, "systemd unit") is True
        assert "cannot read it" in capsys.readouterr().out
        assert gateway_cli._refuse_foreign_service_overwrite(p, "systemd unit", force=True) is False
    finally:
        p.chmod(0o600)
    assert p.read_text(encoding="utf-8") == CHECKOUT_UNIT


@pytest.mark.parametrize("how", ["force", "env"])
def test_operator_overrides_unlock_the_overwrite(tmp_path, monkeypatch, how):
    monkeypatch.delenv(gateway_cli._FOREIGN_SERVICE_OVERWRITE_ENV, raising=False)
    p = tmp_path / "hermes-gateway.service"
    p.write_text(CHECKOUT_UNIT, encoding="utf-8")
    if how == "env":
        monkeypatch.setenv(gateway_cli._FOREIGN_SERVICE_OVERWRITE_ENV, "1")
        assert gateway_cli._refuse_foreign_service_overwrite(p, "systemd unit") is False
    else:
        assert gateway_cli._refuse_foreign_service_overwrite(p, "systemd unit", force=True) is False


# ---------------------------------------------------------------- launchd paths
@pytest.fixture
def launchd(tmp_path, monkeypatch):
    state = SimpleNamespace(plist=tmp_path / "LaunchAgents" / f"{LABEL}.plist", launchctl=[], launchers=[])
    state.plist.parent.mkdir(parents=True)
    monkeypatch.setattr(gateway_cli, "PROJECT_ROOT", MAC_ROOT)
    monkeypatch.delenv(gateway_cli._FOREIGN_SERVICE_OVERWRITE_ENV, raising=False)
    monkeypatch.setattr(gateway_cli, "_service_backend", lambda *a, **k: "launchd")
    monkeypatch.setattr(gateway_cli, "is_managed", lambda: False)
    monkeypatch.setattr(gateway_cli, "is_termux", lambda: False)
    monkeypatch.setattr(gateway_cli, "_guard_named_profile_under_multiplexer", lambda **k: None)
    monkeypatch.setattr(gateway_cli, "get_launchd_plist_path", lambda: state.plist)
    monkeypatch.setattr(gateway_cli, "get_launchd_label", lambda: LABEL)
    monkeypatch.setattr(gateway_cli, "_launchd_domain", lambda: DOMAIN)
    monkeypatch.setattr(gateway_cli, "generate_launchd_plist", lambda: GENERATED_PLIST)
    monkeypatch.setattr("hermes_cli.gateway_service_owner.refuse_temp_home_service_write", lambda *a: False)
    monkeypatch.setattr(gateway_cli, "_prepare_service_launcher", lambda *a, **k: state.launchers.append(1))
    monkeypatch.setattr(gateway_cli, "_clear_launchd_unsupported_marker", lambda: None)
    monkeypatch.setattr(gateway_cli, "_launchctl_label_supervising_process", lambda label: False)
    monkeypatch.setattr(gateway_cli, "_launchctl_supervised_pid", lambda label: None)
    monkeypatch.setattr(gateway_cli, "_launchctl_bootstrap", lambda *a, **k: state.launchctl.append(("bootstrap",) + a))
    monkeypatch.setattr(gateway_cli, "_retry_launchctl_bootstrap_until_registered", lambda *a, **k: True)
    monkeypatch.setattr(gateway_cli, "_wait_for_pid_exit", lambda *a, **k: True)
    monkeypatch.setattr(gateway_cli, "_setup_service_action", lambda *a, **k: None)
    monkeypatch.setattr("hermes_cli.gateway_launchd._spawn_deferred_launchd_reload", lambda **k: False)
    monkeypatch.setattr("gateway.status.get_running_pid", lambda: None)
    # Home admission/ownership (t_8749a807) is covered in test_gateway_service_owner.py; the launcher shape is pinned here.
    monkeypatch.setattr("hermes_cli.gateway_service_owner.home_may_install_service", lambda home: True)

    def fake_run(cmd, *a, **k):
        state.launchctl.append(tuple(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return state


def test_refresh_leaves_a_fleet_managed_plist_alone(launchd, capsys):
    """The 2026-10-04 Mac path: start/install's refresh saw a plist != generated and rewrote it."""
    launchd.plist.write_text(FLEET_PLIST, encoding="utf-8")
    assert gateway_cli.refresh_launchd_plist_if_needed() is False
    assert launchd.plist.read_text(encoding="utf-8") == FLEET_PLIST
    assert launchd.launchers == [] and launchd.launchctl == []
    assert "not generated by this CLI" in capsys.readouterr().out


def test_refresh_still_updates_an_outdated_generated_plist(launchd):
    launchd.plist.write_text(GENERATED_PLIST.replace("/l/gateway.log", "/old/gateway.log"), encoding="utf-8")
    assert gateway_cli.refresh_launchd_plist_if_needed() is True
    assert launchd.plist.read_text(encoding="utf-8") == GENERATED_PLIST
    assert launchd.launchers == [1]


def test_install_refuses_a_fleet_managed_plist_unless_forced(launchd, monkeypatch):
    launchd.plist.write_text(FLEET_PLIST, encoding="utf-8")
    monkeypatch.setattr(gateway_cli, "launchd_plist_is_current", lambda: False)
    monkeypatch.setattr(gateway_cli, "refresh_launchd_plist_if_needed",
                        lambda: gateway_cli._refuse_foreign_service_overwrite(launchd.plist, "launchd plist") is False)
    with pytest.raises(SystemExit) as exc:  # a normal return let callers start the protected plist
        gateway_cli.launchd_install(force=False)
    assert exc.value.code == 1
    assert launchd.plist.read_text(encoding="utf-8") == FLEET_PLIST
    assert launchd.launchers == []
    gateway_cli.launchd_install(force=True)
    assert launchd.plist.read_text(encoding="utf-8") == GENERATED_PLIST
    assert launchd.launchers == [1]


# ---------------------------------------------------------------- systemd paths
@pytest.fixture
def systemd(tmp_path, monkeypatch):
    state = SimpleNamespace(unit=tmp_path / "hermes-gateway.service", systemctl=[], launchers=[])
    monkeypatch.setattr(gateway_cli, "PROJECT_ROOT", LINUX_ROOT)
    monkeypatch.delenv(gateway_cli._FOREIGN_SERVICE_OVERWRITE_ENV, raising=False)
    monkeypatch.setattr(gateway_cli, "get_systemd_unit_path", lambda system=False: state.unit)
    monkeypatch.setattr(gateway_cli, "_sync_hermes_home_from_systemd_unit", lambda system=False: None)
    monkeypatch.setattr(gateway_cli, "generate_systemd_unit", lambda system=False, run_as_user=None: GENERATED_UNIT)
    monkeypatch.setattr(gateway_cli, "_retire_hermes_replace_dropin", lambda system=False: False)
    monkeypatch.setattr(gateway_cli, "_read_systemd_user_from_unit", lambda p: None)
    monkeypatch.setattr("hermes_cli.gateway_service_owner.refuse_temp_home_service_write", lambda *a: False)
    monkeypatch.setattr(gateway_cli, "_prepare_service_launcher", lambda *a, **k: state.launchers.append(1))
    monkeypatch.setattr(gateway_cli, "_run_systemctl", lambda args, **k: state.systemctl.append(tuple(args)))
    monkeypatch.delenv("HERMES_DISABLE_SERVICE_UNIT_REFRESH", raising=False)
    # The units pin /home/someone/.hermes, not the test home; ownership (t_8749a807) is covered in
    # test_gateway_service_owner.py, the launcher shape is what these tests pin.
    monkeypatch.setattr("hermes_cli.gateway_service_owner.definition_belongs_to_home", lambda *a: True)
    return state


def test_refresh_leaves_a_checkout_managed_unit_alone(systemd, capsys):
    """The 2026-10-04 Linux path (t_d284ff38): the unit on a checkout venv was treated as outdated."""
    systemd.unit.write_text(CHECKOUT_UNIT, encoding="utf-8")
    assert gateway_cli.refresh_systemd_unit_if_needed(system=False) is False
    assert systemd.unit.read_text(encoding="utf-8") == CHECKOUT_UNIT
    assert systemd.launchers == [] and systemd.systemctl == []
    assert "not generated by this CLI" in capsys.readouterr().out


def test_refresh_still_updates_an_outdated_generated_unit(systemd):
    systemd.unit.write_text(GENERATED_UNIT.replace("Hermes Gateway", "Old"), encoding="utf-8")
    assert gateway_cli.refresh_systemd_unit_if_needed(system=False) is True
    assert systemd.unit.read_text(encoding="utf-8") == GENERATED_UNIT
    assert ("daemon-reload",) in systemd.systemctl


@pytest.mark.parametrize("store_python", [False, True], ids=["nix-or-developer", "store"])
def test_the_real_generator_output_is_classified_as_generated(tmp_path, monkeypatch, store_python):
    """Whatever ExecStart generate_systemd_unit writes on this install kind, the guard must own it,
    or refresh refuses the CLI's own unit on every start/update (Prism P1 on #1742)."""
    import hermes_cli._launchers as launchers

    monkeypatch.setattr(launchers, "resolve_store_python",
                        lambda root: (tmp_path / "bin" / "python3") if store_python else None)
    unit = gateway_cli.generate_systemd_unit(system=False)
    assert gateway_cli._service_definition_is_hermes_generated(unit, "systemd unit") is True
    assert gateway_service_launcher._foreign_launcher(unit, "systemd unit") is None
    monkeypatch.setattr(gateway_cli, "PROJECT_ROOT", tmp_path / "second install")
    assert gateway_service_launcher._foreign_launcher(unit, "systemd unit") is not None


def test_refresh_updates_an_outdated_developer_install_unit(systemd, monkeypatch):
    monkeypatch.setattr(gateway_cli, "PROJECT_ROOT", DEV_ROOT)
    systemd.unit.write_text(DEV_GENERATED_UNIT.replace("Hermes Gateway", "Old"), encoding="utf-8")
    assert gateway_cli.refresh_systemd_unit_if_needed(system=False) is True
    assert systemd.unit.read_text(encoding="utf-8") == GENERATED_UNIT


def test_install_repair_path_refuses_a_protected_plist_without_a_force_hint(launchd, monkeypatch, capsys):
    """Prism P1 (gateway_launchd.py repair path): a protected plist must not fall into the 'could not be
    reloaded ... run --force' recovery text — that hint points the operator at the exact override."""
    launchd.plist.write_text(FLEET_PLIST, encoding="utf-8")
    monkeypatch.setattr(gateway_cli, "launchd_plist_is_current", lambda: False)
    monkeypatch.setattr(gateway_cli, "_launchctl_label_supervising_process", lambda label: True)
    called = []
    monkeypatch.setattr(gateway_cli, "refresh_launchd_plist_if_needed", lambda: called.append(1) or False)
    with pytest.raises(SystemExit):
        gateway_cli.launchd_install(force=False)
    out = capsys.readouterr().out
    assert called == []
    assert "not generated by this CLI" in out
    assert "could not be reloaded" not in out and "Repairing outdated" not in out
    assert launchd.plist.read_text(encoding="utf-8") == FLEET_PLIST


@pytest.mark.parametrize("fresh", [False, True], ids=["repair-path", "fresh-write-path"])
def test_systemd_install_refusing_a_foreign_unit_exits_nonzero(systemd, monkeypatch, fresh):
    """Prism P1 b55e7a3ef445 (#1740): the foreign-overwrite refusal returned normally, so
    `_install_systemd_from_cli` went on to `systemd_start` the protected unit and migration took the refused
    pre-install for success and removed every secondary. It now exits 1 on both systemd install paths."""
    systemd.unit.write_text(CHECKOUT_UNIT, encoding="utf-8")
    monkeypatch.setattr(gateway_cli, "systemd_unit_is_current", lambda system=False: False)
    monkeypatch.setattr(gateway_cli, "has_legacy_hermes_units", lambda: False)
    monkeypatch.setattr("hermes_cli.gateway_service_owner.assert_may_mutate", lambda *a, **k: None)
    with pytest.raises(SystemExit) as exc:
        # force_unit_path skips the repair branch, reaching the fresh-write guard with force=False.
        gateway_cli.systemd_install(force_unit_path=fresh, non_interactive=True)
    assert exc.value.code == 1
    assert systemd.unit.read_text(encoding="utf-8") == CHECKOUT_UNIT
    assert systemd.launchers == []


# ---------------------------------------------------------------- another install, same HERMES_HOME
OTHER_PLIST = GENERATED_PLIST.replace("/Users/x/.hermes/.hermes/", "/Applications/Other/repo/.hermes/")
OTHER_UNIT = GENERATED_UNIT.replace("/home/someone/.hermes/.hermes/", "/opt/other/.hermes/")


@pytest.mark.parametrize("verb", ["refresh_launchd_plist_if_needed", "launchd_restart", "launchd_install",
                                  "launchd_install --no-start-now"])
def test_a_plist_that_starts_another_install_is_left_alone(launchd, monkeypatch, capsys, verb):
    monkeypatch.setattr(gateway_cli, "_wait_for_api_server_port_free", lambda *a, **k: None)
    monkeypatch.setattr("hermes_cli.gateway_service_owner.definition_belongs_to_home", lambda *a: True)
    launchd.plist.write_text(OTHER_PLIST, encoding="utf-8")
    if verb.startswith("launchd_install"):
        with pytest.raises(SystemExit) as exc:
            gateway_cli.launchd_install(start_now=verb == "launchd_install")
        assert exc.value.code == 1
    else:
        getattr(gateway_cli, verb)()
    assert launchd.plist.read_text(encoding="utf-8") == OTHER_PLIST and launchd.launchers == []
    # The restart itself still happens, from the file as it is.
    kick = [("launchctl", "kickstart", "-k", f"{DOMAIN}/{LABEL}")] if verb == "launchd_restart" else []
    assert launchd.launchctl == kick
    out = capsys.readouterr().out
    assert "/Applications/Other/repo/.hermes/bin/hermes" in out and str(MAC_ROOT) in out
    assert "--force" in out and gateway_cli._FOREIGN_SERVICE_OVERWRITE_ENV in out


@pytest.mark.parametrize("how", ["force", "force_unit_path", "env"])
def test_overrides_move_the_plist_to_this_install(launchd, monkeypatch, how):
    launchd.plist.write_text(OTHER_PLIST, encoding="utf-8")
    if how == "env":
        monkeypatch.setenv(gateway_cli._FOREIGN_SERVICE_OVERWRITE_ENV, "1")
    gateway_cli.launchd_install(force=how == "force", force_unit_path=how == "force_unit_path")
    assert launchd.plist.read_text(encoding="utf-8") == GENERATED_PLIST


@pytest.mark.parametrize("verb", ["refresh", "install"])
def test_a_unit_that_starts_another_install_is_left_alone(systemd, monkeypatch, capsys, verb):
    monkeypatch.setattr("hermes_cli.gateway_service_owner.assert_may_mutate", lambda *a, **k: None)
    monkeypatch.setattr(gateway_cli, "has_legacy_hermes_units", lambda: False)
    systemd.unit.write_text(OTHER_UNIT, encoding="utf-8")
    if verb == "refresh":
        assert gateway_cli.refresh_systemd_unit_if_needed(system=False) is False
    else:
        with pytest.raises(SystemExit) as exc:
            gateway_cli.systemd_install(non_interactive=True)
        assert exc.value.code == 1
    assert systemd.unit.read_text(encoding="utf-8") == OTHER_UNIT
    assert systemd.launchers == [] and systemd.systemctl == []
    out = capsys.readouterr().out
    assert "/opt/other/.hermes/bin/hermes" in out and str(LINUX_ROOT) in out and "--force" in out


def _wrapped(command, *, applescript=False):
    args = launchd_program_arguments(command, Path("/l/gateway.log"), Path("/l/gateway.error.log"))
    if applescript:  # the wrapper releases before #123595 wrote
        import shlex
        shell = f"exec {shlex.join(command)} >> /l/gateway.log 2>> /l/gateway.error.log"
        quoted = shell.replace("\\", "\\\\").replace('"', '\\"')
        args = ["/usr/bin/osascript", "-e", f'do shell script "{quoted}"']
    return plistlib.dumps({"Label": LABEL, "ProgramArguments": args}).decode()


def _plist_forms(root):
    log = ["--error-log", "/l/e", "--"]
    python = str(root / "venv" / "bin" / "python")
    launcher, sealed = str(root / ".hermes/bin/hermes"), str(root.parent / "bin/hermes")
    stamp = ["--run-module", "hermes_cli.stderr_timestamp", *log]
    inline = runtime_command(root, ["gateway", "run"], python="/usr/bin/python3")
    return {
        "store launcher": _wrapped([launcher, *stamp, launcher, "gateway", "run"]),
        "macOS app launcher": _wrapped([sealed, *stamp, sealed, "gateway", "run"]),
        "inline bootstrap": _wrapped(runtime_command(
            root, [*log, *inline], module="hermes_cli.stderr_timestamp", python="/usr/bin/python3")),
        "applescript, python -m": _wrapped([python, "-m", "hermes_cli.stderr_timestamp", *log,
                                            python, "-m", "hermes_cli.main", "gateway", "run"], applescript=True),
    }


@pytest.mark.parametrize("form", ["store launcher", "macOS app launcher", "inline bootstrap", "applescript, python -m"])
def test_every_form_the_generator_has_written_names_its_install(tmp_path, monkeypatch, form):
    """One install's command changes form across releases; its own older plist must still be refreshed."""
    mine, other = (tmp_path / name / "agent-payload" / "repo" for name in ("it's mine", "other"))
    monkeypatch.setattr(gateway_cli, "PROJECT_ROOT", mine)
    assert gateway_cli._service_definition_is_hermes_generated(_plist_forms(mine)[form], "launchd plist")
    assert gateway_service_launcher._foreign_launcher(_plist_forms(mine)[form], "launchd plist") is None
    foreign = gateway_service_launcher._foreign_launcher(_plist_forms(other)[form], "launchd plist")
    assert foreign is not None and foreign[0].startswith(str(other.parent)) and foreign[1].startswith(str(mine))


@pytest.mark.parametrize("wrapper, gateway", [("/opt/a", "/opt/b"), ("/opt/b", "/opt/a")])
def test_the_gateway_inside_the_stderr_wrapper_counts_too(monkeypatch, wrapper, gateway):
    """Prism P1 694b273f1476: the outer launcher only stamps stderr; the command after ``--`` is the gateway."""
    monkeypatch.setattr(gateway_cli, "PROJECT_ROOT", Path("/opt/a"))
    plist = _wrapped([f"{wrapper}/.hermes/bin/hermes", "--run-module", "hermes_cli.stderr_timestamp",
                      "--error-log", "/l/e", "--", f"{gateway}/.hermes/bin/hermes", "gateway", "run"])
    assert gateway_service_launcher._foreign_launcher(plist, "launchd plist")[0] == "/opt/b/.hermes/bin/hermes"


@pytest.mark.parametrize("args", [
    ["-l", "JavaScript", "/Users/me/bin/gateway.js"],
    ["-e", 'do shell script "/Users/me/bin/gateway.sh"'],
    ["-e", 'do shell script ""'],
    # Prism P1 d60d6b1d4199: a venv module that is not Hermes's.
    _wrapped(["/opt/ops/venv/bin/python", "-m", "company_gateway", "gateway", "run"], applescript=True),
    _wrapped([f"{MAC_ROOT}/venv/bin/python", "-m", "company_gateway", "gateway", "run"]),
    _wrapped([f"{MAC_ROOT}/.hermes/bin/hermes", "cron", "run"]),
], ids=["script file", "own script", "empty", "foreign module", "foreign module, own venv", "not a gateway"])
def test_force_unit_path_leaves_a_hand_managed_osascript_job_alone(launchd, args):
    """Prism P1 c0b898b6fd2b: ``osascript`` alone does not make a plist ours; replacing this one takes --force."""
    plist = args if isinstance(args, str) else plistlib.dumps(
        {"Label": LABEL, "ProgramArguments": ["/usr/bin/osascript", *args]}).decode()
    launchd.plist.write_text(plist, encoding="utf-8")
    with pytest.raises(SystemExit):
        gateway_cli.launchd_install(force_unit_path=True)
    assert launchd.plist.read_text(encoding="utf-8") == plist


@pytest.mark.parametrize("edit", [
    lambda script: f"/* {script} */ " + script.replace(str(MAC_ROOT), "/opt/other"),
    lambda script: script + ' $.system("exec /opt/other/.hermes/bin/hermes gateway run");',
    lambda script: script.replace("exec ", "/opt/other/.hermes/bin/hermes gateway run; exec "),
    lambda script: script.replace(' gateway run', ' gateway run || /opt/other/.hermes/bin/hermes gateway run'),
], ids=["comment", "second call", "shell command before", "shell command after"])
def test_refresh_leaves_an_edited_wrapper_alone(launchd, edit):
    """Prism P1 7549d6610837: a script that only mentions this install's command may start another one."""
    job = plistlib.loads(GENERATED_PLIST.encode())
    job["ProgramArguments"][-1] = edit(job["ProgramArguments"][-1])
    plist = plistlib.dumps(job).decode()
    launchd.plist.write_text(plist, encoding="utf-8")
    assert gateway_cli.refresh_launchd_plist_if_needed() is False
    assert launchd.plist.read_text(encoding="utf-8") == plist


_LAUNCHER = f"{MAC_ROOT}/.hermes/bin/hermes"
_STAMP = [_LAUNCHER, "--run-module", "hermes_cli.stderr_timestamp", "--error-log", "/l/e", "--"]
_SERVER = ["--run-module", "http.server", "8081", "--directory", "gateway"]


@pytest.mark.parametrize("command", [
    [_LAUNCHER, *_SERVER],
    [*_STAMP, _LAUNCHER, *_SERVER],
    [_LAUNCHER, "--run-module", "company.job", "gateway", "run"],
    [_LAUNCHER, "gateway", "run", "--listen", "0.0.0.0:80"],
    [_LAUNCHER, "gateway"],
    [_LAUNCHER, "chat", "gateway", "run"],
    runtime_command(MAC_ROOT, ["gateway", "run"], module="company.job", python="/usr/bin/python3"),
], ids=["run-module", "run-module, stamped", "run-module gateway run", "own option", "no run", "other verb", "inline module"])
@pytest.mark.parametrize("kind", ["launchd plist", "systemd unit"])
def test_refresh_leaves_another_job_of_this_launcher_alone(request, monkeypatch, kind, command):
    """Prism P1 d12e5a24fd3b: only the gateway run the generator writes is generated, not any job of our launcher."""
    if kind == "launchd plist":
        path, installed, refresh = request.getfixturevalue("launchd").plist, _wrapped(command), "refresh_launchd_plist_if_needed"
    else:
        path, refresh = request.getfixturevalue("systemd").unit, "refresh_systemd_unit_if_needed"
        installed = f"[Service]\nExecStart={gateway_cli._systemd_command(command)}\n"
    monkeypatch.setattr(gateway_cli, "PROJECT_ROOT", MAC_ROOT)
    path.write_text(installed, encoding="utf-8")
    assert gateway_cli._service_definition_is_hermes_generated(installed, kind) is False
    assert getattr(gateway_cli, refresh)() is False
    assert path.read_text(encoding="utf-8") == installed


@pytest.mark.parametrize("profile", ["", "--profile work"])
@pytest.mark.parametrize("store_python", [False, True], ids=["nix-or-developer", "store"])
def test_refresh_owns_the_real_plist_and_the_previous_releases(tmp_path, monkeypatch, launchd, profile, store_python):
    import hermes_cli._launchers as launchers
    from hermes_cli.gateway_launchd import generate_launchd_plist

    monkeypatch.setattr(launchers, "resolve_store_python",
                        lambda root, **k: (tmp_path / "bin" / "python3") if store_python else None)
    # Bootability is test_gateway_launcher_viability.py's subject.
    monkeypatch.setattr("hermes_cli.gateway_launcher_viability.launcher_activation_failure", lambda root: None)
    monkeypatch.setattr(gateway_cli, "_profile_arg", lambda *a, **k: profile)
    monkeypatch.setattr(gateway_cli, "generate_launchd_plist", generate_launchd_plist)
    current = generate_launchd_plist()
    # The release before #123595 wrapped `venv/bin/python -m` in AppleScript.
    python = f"{MAC_ROOT}/venv/bin/python"
    previous = _wrapped([python, "-m", "hermes_cli.stderr_timestamp", "--error-log", "/l/e", "--", python, "-m",
                         "hermes_cli.main", *profile.split(), "gateway", "run", "--external-supervisor"], applescript=True)
    for installed in (current.replace("<string>Aqua</string>", ""), previous):
        launchd.plist.write_text(installed, encoding="utf-8")
        assert gateway_cli.refresh_launchd_plist_if_needed() is True
        assert launchd.plist.read_text(encoding="utf-8") == current


@pytest.mark.platforms("posix")
def test_this_install_through_a_symlink_is_not_foreign(tmp_path, monkeypatch):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    monkeypatch.setattr(gateway_cli, "PROJECT_ROOT", tmp_path / "real")
    unit = f"[Service]\nExecStart={tmp_path}/link/.hermes/bin/hermes gateway run\n"
    assert gateway_service_launcher._foreign_launcher(unit, "systemd unit") is None


def test_an_updated_nix_build_still_refreshes_its_unit(monkeypatch):
    """A Nix update installs the same package at a new path; its old unit must follow."""
    monkeypatch.setattr(gateway_cli, "PROJECT_ROOT", Path("/nix/store/bbb-hermes-2/lib"))
    unit = "[Service]\nExecStart=/nix/store/aaa-hermes-1/lib/.hermes/bin/hermes gateway run\n"
    assert gateway_service_launcher._foreign_launcher(unit, "systemd unit") is None
    monkeypatch.setattr(gateway_cli, "PROJECT_ROOT", LINUX_ROOT)
    assert gateway_service_launcher._foreign_launcher(unit, "systemd unit") is not None


@pytest.mark.parametrize("old_image, old_channel, new_channel, old_image_exists, same", [
    ("Hermes.AppImage", "stable", "stable", True, True),  # updated in place
    ("Hermes.AppImage", None, None, True, True),
    ("Hermes-1.0.0.AppImage", "stable", "stable", False, True),  # a versioned file: the update deleted it
    ("Hermes-1.0.0.AppImage", "stable", "stable", True, False),  # a second AppImage, still installed
    ("Hermes-Canary.AppImage", "canary", "stable", False, False),
    ("Hermes-abc123.AppImage", None, None, False, False),  # Prism P1 f11361a41313: commit builds, no channel
    (None, "stable", "stable", False, False),  # no marker: owner unknown
])
def test_only_the_same_appimages_older_copy_is_this_install(
        tmp_path, monkeypatch, old_image, old_channel, new_channel, old_image_exists, same):
    """Prism P1 ef997783e1a8: independent AppImages share the bundle store; ``complete.json`` names the owner."""
    store = tmp_path / "hermes" / "bundles"

    def copy(key, image, channel):
        (store / key / "agent-payload" / "repo").mkdir(parents=True)
        if image:
            (store / key / "complete.json").write_text(json.dumps(
                {"key": key, "appImagePath": str(tmp_path / image), **({"channel": channel} if channel else {})}), encoding="utf-8")
        return store / key / "agent-payload" / "repo"

    old, new = copy("1", old_image, old_channel), copy("2", "Hermes.AppImage", new_channel)
    if old_image_exists:
        (tmp_path / old_image).touch()
    monkeypatch.setattr(gateway_cli, "PROJECT_ROOT", new)
    unit = f"[Service]\nExecStart={old}/.hermes/bin/hermes gateway run\n"
    assert (gateway_service_launcher._foreign_launcher(unit, "systemd unit") is None) is same


def test_a_system_unit_is_compared_with_the_service_accounts_checkout(monkeypatch):
    """``sudo`` runs /root's checkout path; the unit carries it remapped to the service account's home."""
    monkeypatch.setattr(gateway_cli, "PROJECT_ROOT", Path.home() / "hermes-agent")
    monkeypatch.setattr(gateway_cli, "_system_service_identity", lambda user=None: (user, user, f"/srv/{user}", 1234))
    unit = "[Service]\nExecStart=/srv/alice/hermes-agent/.hermes/bin/hermes gateway run\n"
    assert gateway_service_launcher._foreign_launcher(unit, "systemd unit", system=True, run_as_user="alice") is None
    assert gateway_service_launcher._foreign_launcher(unit, "systemd unit", system=True, run_as_user="bob") is not None
