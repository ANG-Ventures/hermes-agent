"""`hermes gateway status` on a launchd plist this install leaves alone (t_50b186c7, t_c2fc0e67).

A hand-edited plist (``venv/bin/python -m hermes_cli.main ... gateway run --replace``) and one that starts another
install never match the generated one, so status must not call them stale nor offer ``hermes gateway start``. It says
whose launcher the file starts and how to replace it; "fleet-managed" was wrong on a machine outside the fleet. The launchd report names the profile its label belongs to; systemd prints no
Profile line (the misreading was seen on the Mac only, and under sudo the unit home is adopted after _cmd_status starts).
"""

import os
import shlex
from types import SimpleNamespace

import pytest

import hermes_cli.gateway as gateway_cli
from hermes_cli._launchers import installation_command
from hermes_cli.gateway_service_launcher import _launcher_of
from hermes_constants import get_default_hermes_root

START_HINT = "  Start it with the install or tool that wrote its service definition"
LEAVES_ALONE = ("  This install leaves it alone. To replace it deliberately, run `hermes --profile default gateway "
                "install` with --force or set HERMES_ALLOW_FOREIGN_SERVICE_OVERWRITE=1.")


def _hand_edited(starts):
    return ["ℹ Service definition was edited by hand or written by another tool",
            f"  It starts:    {starts}", f"  This install: {_this_install()}", LEAVES_ALONE]


def _this_install():
    return _launcher_of(installation_command(gateway_cli.PROJECT_ROOT))[0]


# Shape of ~/Library/LaunchAgents/ai.hermes.gateway-aegis.plist on the Studio (read 2026-12-17), paths shortened.
FLEET_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
\t<key>KeepAlive</key>
\t<true/>
\t<key>Label</key>
\t<string>ai.hermes.gateway-aegis</string>
\t<key>ProgramArguments</key>
\t<array>
\t\t<string>/Users/x/.hermes/runtime/hermes-agent/venv/bin/python</string>
\t\t<string>-m</string>
\t\t<string>hermes_cli.main</string>
\t\t<string>--profile</string>
\t\t<string>aegis</string>
\t\t<string>gateway</string>
\t\t<string>run</string>
\t\t<string>--replace</string>
\t</array>
\t<key>RunAtLoad</key>
\t<true/>
</dict>
</plist>
"""

LISTED_WITH_PID = '{\n    "Label" = "ai.hermes.gateway-aegis";\n    "PID" = 4242;\n}'
LISTED_NO_PID = '{\n    "Label" = "ai.hermes.gateway-aegis";\n}'


def _launchd_status(monkeypatch, tmp_path, plist_text, *, listed, list_stdout="", is_current=None,
                    unsupported=False, fallback_pid=None):
    plist_path = tmp_path / "ai.hermes.gateway-aegis.plist"
    monkeypatch.delenv("HERMES_ALLOW_FOREIGN_SERVICE_OVERWRITE", raising=False)
    monkeypatch.setattr(gateway_cli, "get_launchd_plist_path", lambda: plist_path)
    monkeypatch.setattr(gateway_cli, "get_launchd_label", lambda: "ai.hermes.gateway-aegis")
    # A callable is generated after the label patch, so the generated plist matches what status compares.
    plist_path.write_text(plist_text() if callable(plist_text) else plist_text, encoding="utf-8")
    if is_current is not None:
        monkeypatch.setattr(gateway_cli, "launchd_plist_is_current", lambda: is_current)
    monkeypatch.setattr(gateway_cli, "_launchd_unsupported_marker_exists", lambda: unsupported)
    monkeypatch.setattr("gateway.status.get_running_pid", lambda cleanup_stale=False: fallback_pid)
    # The sandbox home stands for the account's own root, as on an ordinary install.
    monkeypatch.setattr("hermes_constants.account_default_hermes_home", get_default_hermes_root)

    def fake_run(cmd, *a, **k):
        if isinstance(cmd, list) and cmd[:2] == ["launchctl", "list"]:
            return SimpleNamespace(returncode=0 if listed else 113, stdout=list_stdout, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(gateway_cli.subprocess, "run", fake_run)
    return plist_path


def _out_lines(capsys):
    return capsys.readouterr().out.splitlines()


def _assert_no_start_advice(lines):
    assert not any("fleet-managed" in line or "safe-gateway-restart" in line for line in lines), lines
    assert not any("hermes gateway start" in line for line in lines), lines
    assert not any("stale" in line for line in lines), lines


def test_hand_edited_plist_names_its_launcher_even_if_comparison_says_current(monkeypatch, tmp_path, capsys):
    path = _launchd_status(monkeypatch, tmp_path, FLEET_PLIST, listed=True, list_stdout=LISTED_WITH_PID,
                           is_current=True)
    gateway_cli.launchd_status()
    assert _out_lines(capsys) == [
        "Profile: aegis",
        f"Launchd plist: {path}",
        *_hand_edited("/Users/x/.hermes/runtime/hermes-agent/venv/bin/python"),
        "✓ Gateway is supervised by launchd (PID 4242)",
        "  Auto-start at login and auto-restart on crash are available.",
    ]


def test_hand_edited_plist_never_reads_stale(monkeypatch, tmp_path, capsys):
    # The real comparison: a fleet plist never equals the generated one.
    path = _launchd_status(monkeypatch, tmp_path, FLEET_PLIST, listed=True, list_stdout=LISTED_WITH_PID)
    assert gateway_cli.launchd_plist_is_current() is False
    gateway_cli.launchd_status()
    lines = _out_lines(capsys)
    assert lines == [
        "Profile: aegis",
        f"Launchd plist: {path}",
        *_hand_edited("/Users/x/.hermes/runtime/hermes-agent/venv/bin/python"),
        "✓ Gateway is supervised by launchd (PID 4242)",
        "  Auto-start at login and auto-restart on crash are available.",
    ]
    _assert_no_start_advice(lines)


def test_hand_edited_not_loaded_points_at_its_owner(monkeypatch, tmp_path, capsys):
    path = _launchd_status(monkeypatch, tmp_path, FLEET_PLIST, listed=False)
    gateway_cli.launchd_status()
    lines = _out_lines(capsys)
    assert lines == [
        "Profile: aegis",
        f"Launchd plist: {path}",
        *_hand_edited("/Users/x/.hermes/runtime/hermes-agent/venv/bin/python"),
        "✗ Gateway service is not loaded",
        "  Service definition exists locally but launchd has not loaded it.",
        START_HINT,
    ]
    _assert_no_start_advice(lines)


def test_hand_edited_unsupported_without_fallback_points_at_its_owner(monkeypatch, tmp_path, capsys):
    _launchd_status(monkeypatch, tmp_path, FLEET_PLIST, listed=True, list_stdout=LISTED_NO_PID, unsupported=True)
    gateway_cli.launchd_status()
    lines = _out_lines(capsys)
    assert "✗ No fallback process is running" in lines
    assert lines[lines.index("✗ No fallback process is running") + 1] == START_HINT
    _assert_no_start_advice(lines)


def test_another_installs_plist_names_both_installs(monkeypatch, tmp_path, capsys):
    path = _launchd_status(monkeypatch, tmp_path, gateway_cli.generate_launchd_plist, listed=False)
    theirs = _this_install()
    monkeypatch.setattr(gateway_cli, "PROJECT_ROOT", tmp_path / "ours")
    gateway_cli.launchd_status()
    lines = _out_lines(capsys)
    assert _this_install() != theirs
    assert lines == [
        "Profile: aegis",
        f"Launchd plist: {path}",
        "ℹ Service definition starts another Hermes install",
        f"  It starts:    {theirs}",
        f"  This install: {_this_install()}",
        LEAVES_ALONE,
        "✗ Gateway service is not loaded",
        "  Service definition exists locally but launchd has not loaded it.",
        START_HINT,
    ]
    _assert_no_start_advice(lines)


@pytest.mark.parametrize("plist, starts", [
    # Only the job inside the generated wrapper was changed: the launcher, not osascript, is what it starts.
    (lambda: gateway_cli.generate_launchd_plist().replace("gateway run", "gateway run --verbose"), None),
    (lambda: FLEET_PLIST.replace("<key>ProgramArguments</key>",
                                 "<key>Program</key><string>/usr/local/bin/wrap</string><key>ProgramArguments</key>"),
     "/usr/local/bin/wrap"),
    (lambda: "not a plist", "(unreadable launcher)"),
])
def test_hand_edited_plist_names_the_program_launchd_runs(monkeypatch, tmp_path, capsys, plist, starts):
    _launchd_status(monkeypatch, tmp_path, plist, listed=False)
    gateway_cli.launchd_status()
    assert _out_lines(capsys)[2:6] == _hand_edited(starts or _this_install())


@pytest.mark.parametrize("root_is", ["the account's", "custom"])
@pytest.mark.parametrize(("reported", "sticky"), [("aegis", "default"), ("default", "aegis")])
def test_the_replace_hint_reaches_the_home_it_reports_on(monkeypatch, tmp_path, capsys, reported, sticky, root_is):
    """Pasted into a new shell, the command must select the reported home: not the sticky profile's, and not the
    same profile of the account's own root when status reported on a custom one."""
    account = tmp_path / "account"
    roots = {"the account's": account / ".hermes", "custom": tmp_path / "hermes alt"}
    for root in roots.values():
        (root / "profiles" / "aegis").mkdir(parents=True)
        (root / "profiles" / "aegis" / "config.yaml").write_text("{}\n", encoding="utf-8")
        (root / "active_profile").write_text(sticky, encoding="utf-8")
    root = roots[root_is]
    home = root if reported == "default" else root / "profiles" / reported
    monkeypatch.setattr("sys.argv", ["hermes"])
    from hermes_cli import main as hermes_main

    _launchd_status(monkeypatch, tmp_path, FLEET_PLIST, listed=False)
    monkeypatch.setattr("hermes_constants.account_default_hermes_home", lambda: roots["the account's"])
    monkeypatch.setattr("hermes_constants._get_platform_default_hermes_home", lambda: roots["the account's"])
    monkeypatch.setattr("hermes_cli.profiles._get_default_hermes_home", lambda: roots["the account's"])
    monkeypatch.setenv("HERMES_HOME", str(home))
    gateway_cli.launchd_status()
    words = shlex.split(_out_lines(capsys)[5].split("`")[1])

    monkeypatch.delenv("HERMES_HOME")
    if words[0].startswith("HERMES_HOME="):
        monkeypatch.setenv("HERMES_HOME", words.pop(0).partition("=")[2])
    monkeypatch.setattr("sys.argv", [*words, "--force"])
    hermes_main._apply_profile_override()
    assert os.environ["HERMES_HOME"] == str(home)
    assert words[0] == "hermes" and words[-2:] == ["gateway", "install"]


def test_generated_stale_plist_keeps_start_advice(monkeypatch, tmp_path, capsys):
    # A plist this CLI generated (osascript launcher) that has since drifted is stale: the old advice stands.
    def stale():
        return gateway_cli.generate_launchd_plist().replace("<integer>30</integer>", "<integer>10</integer>", 1)

    path = _launchd_status(monkeypatch, tmp_path, stale, listed=True, list_stdout=LISTED_WITH_PID)
    gateway_cli.launchd_status()
    assert _out_lines(capsys)[:4] == [
        "Profile: aegis",
        f"Launchd plist: {path}",
        "⚠ Service definition is stale relative to the current Hermes install",
        "  Run: hermes gateway start",
    ]


def test_generated_not_loaded_keeps_start_advice(monkeypatch, tmp_path, capsys):
    path = _launchd_status(monkeypatch, tmp_path, gateway_cli.generate_launchd_plist, listed=False)
    gateway_cli.launchd_status()
    assert _out_lines(capsys) == [
        "Profile: aegis",
        f"Launchd plist: {path}",
        "✓ Service definition matches the current Hermes install",
        "✗ Gateway service is not loaded",
        "  Service definition exists locally but launchd has not loaded it.",
        "  Run: hermes gateway start",
    ]


def test_systemd_status_prints_no_profile_line(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("hermes_cli.gateway_profile_lifecycle.print_parked_status", lambda: False)
    monkeypatch.setattr(gateway_cli, "get_gateway_runtime_snapshot",
                        lambda system=False: gateway_cli.GatewayRuntimeSnapshot(manager="systemd"))
    monkeypatch.setattr(gateway_cli, "named_profile_served_by_running_multiplexer", lambda: False)
    monkeypatch.setattr(gateway_cli, "_installed_service_kind_for", lambda probe: "systemd")
    monkeypatch.setattr(gateway_cli, "_select_systemd_scope", lambda system: False)
    monkeypatch.setattr(gateway_cli, "get_systemd_unit_path", lambda system=False: tmp_path / "absent.service")
    for name in ("_print_gateway_process_mismatch", "_print_multiplex_standalone_reason", "_print_served_ingress_urls",
                 "_print_duplicate_credential_warnings", "_print_other_profiles_gateway_status"):
        monkeypatch.setattr(gateway_cli, name, lambda *a, **k: None)
    gateway_cli._cmd_status(SimpleNamespace(deep=False, full=False, system=False))
    lines = _out_lines(capsys)
    assert lines, "systemd status printed nothing"
    assert not any(line.startswith("Profile:") for line in lines), lines
