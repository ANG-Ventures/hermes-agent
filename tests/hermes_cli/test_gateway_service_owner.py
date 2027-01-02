"""Gateway service-definition writes belong to the home the definition pins (t_8749a807).

2026-10-04: a kanban worker started a scratch E2E gateway on a pool host with
``HERMES_HOME=/srv/ci/scratch/...``. Its service name collided with the host's bare
``hermes-gateway`` unit and the on-boot refresh rewrote that unit (WorkingDirectory and
HERMES_HOME pointed at the scratch dir), so every later restart died ``200/CHDIR``.
The collision is simulated by pointing the unit/plist path at a file that pins another home.
"""

import os
import plistlib
from pathlib import Path
from types import SimpleNamespace

import pytest

import hermes_cli.gateway as gw
from hermes_cli import gateway_launchd, gateway_service_owner
from hermes_cli.gateway_service_owner import INSTALL_DISABLED_ENV

_REAL_RETIRE_DROPIN = gw._retire_hermes_replace_dropin
_REAL_IS_CURRENT = gw.systemd_unit_is_current
LEGACY_DROPIN = ("# Added to end the gateway respawn storm\n[Service]\nExecStart=\n"
                 "ExecStart=/usr/bin/hermes gateway run --replace\n")

REAL_UNIT = (
    "[Service]\n"
    "ExecStart=/home/someone/.hermes/hermes-agent/.hermes/bin/hermes gateway run\n"
    "WorkingDirectory={home}\n"
    'Environment="HERMES_HOME={home}"\n'
    "SuccessExitStatus=75\n"
)


@pytest.fixture
def homes(tmp_path, monkeypatch):
    real = tmp_path / "account" / ".hermes"
    scratch = tmp_path / "srv-ci-scratch" / "t_d284ff38" / "profile"
    real.mkdir(parents=True)
    scratch.mkdir(parents=True)
    # The process is the scratch gateway; the temp-dir guard is the OTHER defence
    # (/srv/ci/scratch is not a temp dir), so it is out of the way here.
    monkeypatch.setenv("HERMES_HOME", str(scratch))
    monkeypatch.setattr(gateway_service_owner, "refuse_temp_home_service_write", lambda definition, kind: False)
    return SimpleNamespace(real=real, scratch=scratch)


@pytest.fixture
def systemd_unit(tmp_path, homes, monkeypatch):
    unit = tmp_path / "systemd" / "hermes-gateway.service"
    unit.parent.mkdir()
    unit.write_text(REAL_UNIT.format(home=homes.real), encoding="utf-8")
    calls = []
    monkeypatch.setattr(gw, "get_systemd_unit_path", lambda system=False: unit)
    monkeypatch.setattr(gw, "systemd_unit_is_current", lambda system=False: False)
    monkeypatch.setattr(gw, "_retire_hermes_replace_dropin", lambda system=False: False)
    monkeypatch.setattr(gw, "_prepare_service_launcher", lambda system=False, run_as_user=None: None)
    monkeypatch.setattr(gw, "_run_systemctl", lambda args, **kw: calls.append(tuple(args)) or
                        SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(gw, "has_legacy_hermes_units", lambda: False)
    # Both homes may own a host service, so what refuses below is the OWNERSHIP check, not admission.
    monkeypatch.setattr(gw, "_native_service_homes", lambda: {homes.real.resolve(), homes.scratch.resolve()})
    monkeypatch.setattr(gw, "_ensure_linger_enabled", lambda *a, **k: True)
    monkeypatch.setattr(gw, "print_systemd_scope_conflict_warning", lambda: None)
    monkeypatch.setattr(gw, "print_legacy_unit_warning", lambda: None)
    monkeypatch.setattr(gw, "generate_systemd_unit", lambda system=False, run_as_user=None:
                        REAL_UNIT.format(home=Path(gw.get_hermes_home())))
    return SimpleNamespace(path=unit, calls=calls, original=unit.read_text(encoding="utf-8"))


class TestSystemdWriters:
    def test_boot_refresh_leaves_unit_pinned_to_another_home_untouched(self, systemd_unit, capsys):
        assert gw.refresh_systemd_unit_if_needed(system=False) is False
        assert systemd_unit.path.read_text(encoding="utf-8") == systemd_unit.original
        assert ("daemon-reload",) not in systemd_unit.calls
        assert "Refusing to rewrite" in capsys.readouterr().out

    def test_boot_refresh_still_rewrites_its_own_stale_unit(self, systemd_unit, homes, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(homes.real))
        # This install's launcher, so the foreign-definition guard (#1742) admits the rewrite.
        monkeypatch.setattr(gw, "PROJECT_ROOT", Path("/opt/v"))
        systemd_unit.path.write_text("ExecStart=/opt/v/.hermes/bin/hermes gateway run --replace\n"
                                     + f'Environment="HERMES_HOME={homes.real}"\n')
        # refresh's own test belt refuses a generated unit naming a pytest tmpdir; any marker-free body works.
        monkeypatch.setattr(gw, "generate_systemd_unit", lambda system=False, run_as_user=None: "ExecStart=new\n")
        assert gw.refresh_systemd_unit_if_needed(system=False) is True
        assert systemd_unit.path.read_text(encoding="utf-8") == "ExecStart=new\n"
        assert ("daemon-reload",) in systemd_unit.calls

    def test_force_install_does_not_overwrite_another_homes_unit(self, systemd_unit):
        with pytest.raises(SystemExit) as exc:
            gw.systemd_install(force=True, non_interactive=True)
        assert exc.value.code == 1
        assert systemd_unit.path.read_text(encoding="utf-8") == systemd_unit.original
        assert ("daemon-reload",) not in systemd_unit.calls

    def test_force_unit_path_repoints_the_unit(self, systemd_unit, homes):
        gw.systemd_install(force_unit_path=True, non_interactive=True)
        assert f"HERMES_HOME={homes.scratch}" in systemd_unit.path.read_text(encoding="utf-8")

    def test_worker_kill_switch_blocks_refresh_of_own_unit(self, systemd_unit, homes, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(homes.real))
        monkeypatch.setenv(INSTALL_DISABLED_ENV, "1")
        systemd_unit.path.write_text("ExecStart=old\n" + f'Environment="HERMES_HOME={homes.real}"\n')
        monkeypatch.setattr(gw, "generate_systemd_unit", lambda system=False, run_as_user=None: "ExecStart=new\n")
        assert gw.refresh_systemd_unit_if_needed(system=False) is False
        assert systemd_unit.path.read_text(encoding="utf-8").startswith("ExecStart=old")
        assert ("daemon-reload",) not in systemd_unit.calls


    @pytest.fixture
    def current_unit_with_dropin(self, systemd_unit, homes, monkeypatch):
        # The unit is current, so the only pending mutation is the legacy --replace drop-in.
        monkeypatch.setenv("HERMES_HOME", str(homes.real))
        monkeypatch.setattr(gw, "systemd_unit_is_current", lambda system=False: True)
        monkeypatch.setattr(gw, "_retire_hermes_replace_dropin", _REAL_RETIRE_DROPIN)
        dropin = systemd_unit.path.parent / f"{systemd_unit.path.name}.d" / "20-replace.conf"
        dropin.parent.mkdir()
        dropin.write_text(LEGACY_DROPIN, encoding="utf-8")
        return dropin

    def test_worker_kill_switch_blocks_dropin_retirement_on_current_unit(
            self, systemd_unit, current_unit_with_dropin, monkeypatch):
        monkeypatch.setenv(INSTALL_DISABLED_ENV, "1")
        assert gw.refresh_systemd_unit_if_needed(system=False) is False
        assert current_unit_with_dropin.exists()
        assert ("daemon-reload",) not in systemd_unit.calls

    def test_current_unit_still_retires_its_dropin(self, systemd_unit, current_unit_with_dropin):
        assert gw.refresh_systemd_unit_if_needed(system=False) is True
        assert not current_unit_with_dropin.exists()
        assert ("daemon-reload",) in systemd_unit.calls

    def test_force_unit_path_repoints_an_existing_system_unit(self, systemd_unit, homes, monkeypatch):
        # Under --system the installed unit's home is adopted into os.environ (sudo strips HERMES_HOME);
        # an explicit repoint must keep the caller's home instead.
        monkeypatch.setattr(gw, "_require_root_for_system_service", lambda action: None)
        monkeypatch.setattr(gw, "_read_systemd_user_from_unit", lambda path: None)
        gw.systemd_install(system=True, force_unit_path=True, non_interactive=True)
        assert f"HERMES_HOME={homes.scratch}" in systemd_unit.path.read_text(encoding="utf-8")
        assert Path(gw.get_hermes_home()) == homes.scratch

    @pytest.fixture
    def legacy_units(self, monkeypatch):
        removed = []
        monkeypatch.setattr(gw, "has_legacy_hermes_units", lambda: True)
        monkeypatch.setattr(gw, "remove_legacy_hermes_units",
                            lambda interactive=True, dry_run=False: removed.append(interactive) or (1, []))
        return removed

    def test_refused_install_removes_no_legacy_units(self, systemd_unit, legacy_units):
        # Removing the legacy units and then refusing the install left the host with no gateway at all.
        with pytest.raises(SystemExit):
            gw.systemd_install(non_interactive=True)
        assert legacy_units == []
        assert systemd_unit.path.read_text(encoding="utf-8") == systemd_unit.original

    def test_foreign_definition_refusal_removes_no_legacy_units(self, systemd_unit, homes, legacy_units, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(homes.real))  # own home: the foreign-launcher guard refuses
        hand_managed = ("ExecStart=/opt/v/venv/bin/python -m hermes_cli.main gateway run --replace\n"
                        f'Environment="HERMES_HOME={homes.real}"\n')
        systemd_unit.path.write_text(hand_managed, encoding="utf-8")
        with pytest.raises(SystemExit):  # refused, and non-zero so no caller starts the protected unit
            gw.systemd_install(non_interactive=True)
        assert legacy_units == []
        assert systemd_unit.path.read_text(encoding="utf-8") == hand_managed

    def test_admitted_install_still_removes_legacy_units(self, systemd_unit, homes, legacy_units):
        systemd_unit.path.unlink()
        gw.systemd_install(non_interactive=True)
        assert legacy_units == [False]
        assert systemd_unit.path.exists()

    @pytest.mark.parametrize("failing_step", ["launcher", "enable"])
    def test_install_failing_after_admission_removes_no_legacy_units(
            self, systemd_unit, homes, legacy_units, monkeypatch, failing_step):
        # Prism 0f20e9a5c8b1 (#1740 @63c6f83d): legacy units were stopped and unlinked BEFORE the launcher
        # preparation, the write and the enable; any of those failing left the host with no gateway at all.
        systemd_unit.path.unlink()
        if failing_step == "launcher":
            def _boom(system=False, run_as_user=None):
                raise RuntimeError("launcher preparation failed")
            monkeypatch.setattr(gw, "_prepare_service_launcher", _boom)
        else:
            def _systemctl(args, **kw):
                if args[0] == "enable":
                    raise RuntimeError("systemctl enable failed")
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            monkeypatch.setattr(gw, "_run_systemctl", _systemctl)
        with pytest.raises(RuntimeError):
            gw.systemd_install(non_interactive=True)
        assert legacy_units == []

    def test_install_exits_nonzero_when_legacy_units_remain(self, systemd_unit, homes, monkeypatch, capsys):
        # Prism 19071f3898ec (#1766 @ca89c470): removal reports leftovers in its return value. A zero return
        # here let `install --start-now` / setup start the new unit next to the legacy gateway's bot token.
        left = Path("/etc/systemd/system/hermes.service")
        monkeypatch.setattr(gw, "has_legacy_hermes_units", lambda: True)
        monkeypatch.setattr(gw, "remove_legacy_hermes_units", lambda interactive=True, dry_run=False: (0, [left]))
        systemd_unit.path.unlink()
        with pytest.raises(SystemExit) as exc:
            gw.systemd_install(non_interactive=True)
        assert exc.value.code not in (0, None)
        assert str(left) in capsys.readouterr().out

    def test_install_can_defer_legacy_unit_removal(self, systemd_unit, homes, legacy_units):
        # The migration's preparatory install can still be rolled back, so it removes nothing.
        systemd_unit.path.unlink()
        gw.systemd_install(non_interactive=True, remove_legacy_units=False)
        assert legacy_units == []
        assert systemd_unit.path.exists()

    def test_worker_kill_switch_blocks_direct_install(self, systemd_unit, homes, monkeypatch):
        # ensure_gateway_service / setup wizard / migrate call systemd_install without _cmd_install.
        systemd_unit.path.unlink()
        monkeypatch.setenv(INSTALL_DISABLED_ENV, "1")
        with pytest.raises(SystemExit):
            gw.systemd_install(non_interactive=True)
        assert not systemd_unit.path.exists()
        assert systemd_unit.calls == []


    def test_refused_install_never_starts_the_other_homes_service(self, systemd_unit, monkeypatch):
        # `gateway install` starts the service after systemd_install returns; a refusal that returned
        # normally started the foreign-home gateway it had just refused to touch.
        started = []
        monkeypatch.setattr(gw, "systemd_start", lambda system=False: started.append(system))
        args = SimpleNamespace(start_now=True, start_on_login=True, force_unit_path=False)
        with pytest.raises(SystemExit):
            gw._install_systemd_from_cli(args, force=False, system=False, run_as_user=None)
        assert started == []
        assert systemd_unit.path.read_text(encoding="utf-8") == systemd_unit.original


    @pytest.fixture
    def system_scope(self, monkeypatch):
        monkeypatch.setattr(gw, "_require_root_for_system_service", lambda action: None)
        monkeypatch.setattr(gw, "_read_systemd_user_from_unit", lambda path: None)
        monkeypatch.setattr(gw, "_ensure_system_service_linger", lambda *a, **k: True, raising=False)

    def test_system_install_checks_the_callers_home_before_adopting_the_units(
            self, systemd_unit, system_scope):
        # HERMES_HOME is explicitly the scratch home; the system unit pins the real one. Adopting the
        # unit's home first made the ownership check compare the unit with itself and --force rewrote it.
        with pytest.raises(SystemExit):
            gw.systemd_install(system=True, force=True, non_interactive=True)
        assert systemd_unit.path.read_text(encoding="utf-8") == systemd_unit.original
        assert ("daemon-reload",) not in systemd_unit.calls

    def test_system_refresh_checks_the_callers_home_before_adopting_the_units(
            self, systemd_unit, monkeypatch, capsys):
        def is_current(system=False):  # the production chokepoint adopts the unit's home, then compares
            gw._sync_hermes_home_from_systemd_unit(system=system)
            return False
        monkeypatch.setattr(gw, "systemd_unit_is_current", is_current)
        assert gw.refresh_systemd_unit_if_needed(system=True) is False
        assert systemd_unit.path.read_text(encoding="utf-8") == systemd_unit.original
        assert "Refusing to rewrite" in capsys.readouterr().out

    def test_sudo_stripped_home_still_adopts_the_system_unit(self, systemd_unit, homes, system_scope, monkeypatch):
        # sudo strips HERMES_HOME (the process falls back to its native default, root's): adoption is what
        # names the right home, and the unit is that home's own.
        monkeypatch.delenv("HERMES_HOME")
        monkeypatch.setattr(gw, "_native_service_homes", lambda: {gw.get_hermes_home().resolve()})
        with gateway_service_owner.service_operation():  # the adoption lasts for one service command (upstream v0.24)
            gw.systemd_install(system=True, force=True, non_interactive=True)
            assert Path(gw.get_hermes_home()) == homes.real
        assert "HERMES_HOME" not in os.environ
        assert f"HERMES_HOME={homes.real}" in systemd_unit.path.read_text(encoding="utf-8")

    def test_direct_install_refuses_a_scratch_home(self, systemd_unit, homes, monkeypatch):
        # setup / ensure_gateway_service call systemd_install without `gateway install`'s admission check.
        monkeypatch.setattr(gw, "_native_service_homes", lambda: {homes.real.resolve()})
        systemd_unit.path.unlink()
        with pytest.raises(SystemExit):
            gw.systemd_install(non_interactive=True)
        assert not systemd_unit.path.exists()
        assert systemd_unit.calls == []


class TestRefusalLeavesTheEnvironmentAlone:
    """A refused mutation must not adopt the other home into os.environ (Prism on #1740: the setup wizard
    caught the refusal and went on with the FOREIGN home as its HERMES_HOME; a second refresh then passed)."""

    @pytest.fixture
    def system_scope(self, monkeypatch):
        monkeypatch.setattr(gw, "_require_root_for_system_service", lambda action: None)
        monkeypatch.setattr(gw, "_read_systemd_user_from_unit", lambda path: None)
        monkeypatch.setattr(gw, "_ensure_system_service_linger", lambda *a, **k: True, raising=False)
        # The production compare, with its os.environ adoption: that adoption is what these tests pin.
        monkeypatch.setattr(gw, "systemd_unit_is_current", _REAL_IS_CURRENT)

    def test_refused_system_install_keeps_the_callers_home(self, systemd_unit, homes, system_scope):
        with pytest.raises(SystemExit):
            gw.systemd_install(system=True, force=True, non_interactive=True)
        assert Path(gw.get_hermes_home()) == homes.scratch
        assert gw._explicit_hermes_home() == homes.scratch
        # Nothing adopted: a second, forced attempt is refused the same way, not admitted as "its own".
        with pytest.raises(SystemExit):
            gw.systemd_install(system=True, force=True, non_interactive=True)
        assert systemd_unit.path.read_text(encoding="utf-8") == systemd_unit.original

    def test_refused_system_refresh_keeps_the_callers_home(self, systemd_unit, homes, system_scope):
        assert gw.refresh_systemd_unit_if_needed(system=True) is False
        assert Path(gw.get_hermes_home()) == homes.scratch
        assert gw.refresh_systemd_unit_if_needed(system=True) is False
        assert systemd_unit.path.read_text(encoding="utf-8") == systemd_unit.original

    def test_refused_system_uninstall_keeps_the_callers_home_and_the_unit(self, systemd_unit, homes, system_scope,
                                                                          monkeypatch):
        monkeypatch.setattr(gw, "_systemd_scope_preamble", lambda action, system, **k: system)
        gw.systemd_uninstall(system=True)
        assert Path(gw.get_hermes_home()) == homes.scratch
        assert systemd_unit.path.exists()
        assert all(call[0] not in ("stop", "disable") for call in systemd_unit.calls)

    def test_setup_wizard_catch_path_keeps_the_callers_home(self, systemd_unit, homes, system_scope, monkeypatch):
        from hermes_cli import gateway_setup_wizard as wiz
        started = []
        monkeypatch.setattr(gw, "prompt_yes_no", lambda *a, **k: True)
        monkeypatch.setattr(gw, "is_wsl", lambda: False)
        monkeypatch.setattr(gw, "prompt_linux_gateway_install_scope", lambda: "system")
        monkeypatch.setattr(gw, "_default_system_service_user", lambda: "ace")
        monkeypatch.setattr(gw, "_system_service_identity",
                            lambda run_as_user=None: ("ace", "ace", str(homes.real.parent), 1000))
        monkeypatch.setattr(gw.os, "geteuid", lambda: 0, raising=False)
        monkeypatch.setattr(gw, "_setup_service_action", lambda *a, **k: started.append(a))
        wiz._wizard_install_service("systemd")
        assert started == [], "a refused install must not start the other home's service"
        assert Path(gw.get_hermes_home()) == homes.scratch
        assert systemd_unit.path.read_text(encoding="utf-8") == systemd_unit.original


class TestRemovers:
    def test_legacy_unit_removal_skips_a_unit_pinning_another_home(self, systemd_unit, homes, monkeypatch, tmp_path):
        monkeypatch.setenv("HERMES_HOME", str(homes.real))
        own = tmp_path / "systemd" / "hermes.service"
        own.write_text(REAL_UNIT.format(home=homes.real), encoding="utf-8")
        monkeypatch.setattr(gw, "_find_legacy_hermes_units", lambda: [
            ("hermes.service", own, False), ("hermes-gateway-old.service", systemd_unit.path, False)])
        systemd_unit.path.write_text(REAL_UNIT.format(home=homes.scratch), encoding="utf-8")
        removed, remaining = gw.remove_legacy_hermes_units(interactive=False)
        assert removed == 1 and not own.exists()
        assert remaining == [systemd_unit.path] and systemd_unit.path.exists()

    def test_worker_kill_switch_blocks_legacy_unit_removal(self, systemd_unit, homes, monkeypatch, tmp_path):
        monkeypatch.setenv("HERMES_HOME", str(homes.real))
        monkeypatch.setenv(INSTALL_DISABLED_ENV, "1")
        monkeypatch.setattr(gw, "_find_legacy_hermes_units", lambda: [("hermes.service", systemd_unit.path, False)])
        removed, remaining = gw.remove_legacy_hermes_units(interactive=False)
        assert removed == 0 and remaining == [systemd_unit.path] and systemd_unit.path.exists()
        assert systemd_unit.calls == []

    def test_uninstall_leaves_another_homes_unit(self, systemd_unit, monkeypatch):
        monkeypatch.setattr(gw, "_systemd_scope_preamble", lambda action, system, **k: system)
        gw.systemd_uninstall(system=False)
        assert systemd_unit.path.exists() and systemd_unit.calls == []

    def test_worker_kill_switch_blocks_uninstall_of_own_unit(self, systemd_unit, homes, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(homes.real))
        monkeypatch.setenv(INSTALL_DISABLED_ENV, "1")
        monkeypatch.setattr(gw, "_systemd_scope_preamble", lambda action, system, **k: system)
        gw.systemd_uninstall(system=False)
        assert systemd_unit.path.exists() and systemd_unit.calls == []


class TestRunAsUserRemap:
    """P2 890f17d44d83: a --system unit installed with --run-as-user pins the SERVICE user's home
    (/home/alice/.hermes), not root's; the operator's reinstall from /root/.hermes owns it."""

    def test_reinstall_of_a_remapped_system_unit_is_admitted(self, systemd_unit, tmp_path, monkeypatch):
        root_home, alice_home = tmp_path / "root", tmp_path / "alice"
        for h in (root_home / ".hermes", alice_home / ".hermes"):
            h.mkdir(parents=True)
        monkeypatch.setattr(Path, "home", staticmethod(lambda: root_home))
        monkeypatch.setenv("HERMES_HOME", str(root_home / ".hermes"))
        monkeypatch.setattr(gw, "_require_root_for_system_service", lambda action: None)
        monkeypatch.setattr(gw, "_read_systemd_user_from_unit", lambda path: "alice")
        monkeypatch.setattr(gw, "_system_service_identity",
                            lambda run_as_user=None: ("alice", "alice", str(alice_home), 1001))
        monkeypatch.setattr(gw, "_ensure_system_service_linger", lambda *a, **k: True, raising=False)
        monkeypatch.setattr(gw, "_native_service_homes", lambda: {(root_home / ".hermes").resolve()})
        systemd_unit.path.write_text(REAL_UNIT.format(home=alice_home / ".hermes"), encoding="utf-8")
        monkeypatch.setattr(gw, "generate_systemd_unit", lambda system=False, run_as_user=None:
                            "User=alice\n" + REAL_UNIT.format(home=alice_home / ".hermes"))
        gw.systemd_install(system=True, force=True, run_as_user="alice", non_interactive=True)
        assert systemd_unit.path.read_text(encoding="utf-8").startswith("User=alice")
        assert ("daemon-reload",) in systemd_unit.calls


class TestPinnedHomeParsing:
    """The owner check reads HERMES_HOME the way systemd does; a missed pin reads as "unowned"."""

    def test_comment_inside_a_continuation_does_not_lose_the_pin(self, tmp_path):
        # systemd.syntax: a comment line inside a continued line is skipped and the continuation goes on.
        unit = tmp_path / "u.service"
        unit.write_text('[Service]\nEnvironment="PATH=/usr/bin" \\\n# the home\n  "HERMES_HOME=/srv/other"\n',
                        encoding="utf-8")
        assert gw._hermes_home_pinned_by_unit(unit) == "/srv/other"

    def test_only_the_service_section_pins(self, tmp_path):
        unit = tmp_path / "u.service"
        unit.write_text('[Unit]\nEnvironment="HERMES_HOME=/srv/other"\n[Service]\nExecStart=/x\n'
                        '[Install]\nEnvironment="HERMES_HOME=/srv/install"\n', encoding="utf-8")
        assert gw._hermes_home_pinned_by_unit(unit) is None
        unit.write_text('[Service]\nEnvironment="HERMES_HOME=/srv/other"\n[Install]\nEnvironment=\n',
                        encoding="utf-8")
        assert gw._hermes_home_pinned_by_unit(unit) == "/srv/other", "an [Install] reset must not clear [Service]"

    def test_environment_file_overrides_environment(self, tmp_path):
        env_file = tmp_path / "gw.env"
        env_file.write_text("HERMES_HOME=/srv/from-file\n", encoding="utf-8")
        unit = tmp_path / "u.service"
        unit.write_text(f'[Service]\nEnvironment="HERMES_HOME=/srv/inline"\nEnvironmentFile=-{env_file}\n',
                        encoding="utf-8")
        assert gw._hermes_home_pinned_by_unit(unit) == "/srv/from-file"
        unit.write_text(f'[Service]\nEnvironment="HERMES_HOME=/srv/inline"\nEnvironmentFile=-{tmp_path}/missing\n',
                        encoding="utf-8")
        assert gw._hermes_home_pinned_by_unit(unit) == "/srv/inline"

    def test_parser_follows_systemd_grammar_end_to_end(self):
        """ONE parser (vendored from the fleet gateway-unit lint): section state, continuation across a
        comment, quoted multi-assign words, specifier expansion, reset, EnvironmentFile and UnsetEnvironment."""
        from hermes_cli import gateway_unit_parse as p
        assert list(p.unit_assignments("[Service]\nA=1 \\\n# c\n 2\n")) == [("Service", "A", "1  2")]
        text = ('[Service]\nEnvironment="A=x y" B=%%h \\\n; note\n C=%h/.v\nUnsetEnvironment=B\n'
                '[Install]\nEnvironment=\n')
        assert p.environment_of([text], "/home/u") == {"A": "x y", "C": "/home/u/.v"}
        files = {"/etc/gw.env": 'C="/srv/file"\n'}
        assert p.environment_of(["[Service]\nEnvironment=C=/inline\nEnvironmentFile=/etc/gw.env\n"], None,
                                env_files=files) == {"C": "/srv/file"}

    @pytest.mark.parametrize("line", [
        'Environment="PATH=/usr/bin" "HERMES_HOME={home}"',
        "Environment=PATH=/usr/bin HERMES_HOME={home}",
        'Environment="HERMES_HOME=/elsewhere" "HERMES_HOME={home}"',
    ])
    def test_multi_assignment_lines_pin_the_home(self, tmp_path, line):
        unit = tmp_path / "u.service"
        unit.write_text("[Service]\n" + line.format(home="/srv/other") + "\n", encoding="utf-8")
        assert gw._hermes_home_pinned_by_unit(unit) == "/srv/other"

    def test_later_assignment_wins_and_empty_environment_resets(self, tmp_path):
        unit = tmp_path / "u.service"
        unit.write_text('[Service]\nEnvironment="HERMES_HOME=/a"\nEnvironment="HERMES_HOME=/b"\n', encoding="utf-8")
        assert gw._hermes_home_pinned_by_unit(unit) == "/b"
        unit.write_text('[Service]\nEnvironment="HERMES_HOME=/a"\nEnvironment=\n', encoding="utf-8")
        assert gw._hermes_home_pinned_by_unit(unit) is None

    @pytest.mark.parametrize("body", [
        'Environment = "HERMES_HOME={home}"',
        'Environment="PATH=/usr/bin" \\\n    "HERMES_HOME={home}"',
        'Environment=\\\n HERMES_HOME={home}',
    ])
    def test_spacing_and_continuation_lines_pin_the_home(self, tmp_path, body):
        unit = tmp_path / "u.service"
        unit.write_text("[Service]\n" + body.format(home="/srv/other") + "\n", encoding="utf-8")
        assert gw._hermes_home_pinned_by_unit(unit) == "/srv/other"

    def test_commented_assignment_pins_nothing(self, tmp_path):
        unit = tmp_path / "u.service"
        unit.write_text('[Service]\n# Environment="HERMES_HOME=/srv/other"\n', encoding="utf-8")
        assert gw._hermes_home_pinned_by_unit(unit) is None

    def test_quoted_value_with_escapes_round_trips(self, tmp_path):
        unit = tmp_path / "u.service"
        unit.write_text("[Service]\n" + gw._systemd_env_line("HERMES_HOME", '/srv/o"d%dir'), encoding="utf-8")
        assert gw._hermes_home_pinned_by_unit(unit) == '/srv/o"d%dir'

    def test_multi_assignment_unit_of_another_home_is_not_overwritten(self, systemd_unit, homes):
        systemd_unit.path.write_text(
            f'[Service]\nEnvironment="PATH=/usr/bin" "HERMES_HOME={homes.real}"\n', encoding="utf-8")
        original = systemd_unit.path.read_text(encoding="utf-8")
        with pytest.raises(SystemExit):
            gw.systemd_install(force=True, non_interactive=True)
        assert systemd_unit.path.read_text(encoding="utf-8") == original


class TestLaunchdWriters:
    def test_boot_refresh_leaves_plist_pinned_to_another_home_untouched(self, tmp_path, homes, monkeypatch):
        plist = tmp_path / "ai.hermes.gateway.plist"
        plist.write_bytes(plistlib.dumps({"Label": "ai.hermes.gateway",
                                          "EnvironmentVariables": {"HERMES_HOME": str(homes.real)}}))
        original = plist.read_bytes()
        monkeypatch.setattr(gw, "get_launchd_plist_path", lambda: plist)
        monkeypatch.setattr(gw, "launchd_plist_is_current", lambda: False)
        monkeypatch.setattr(gw, "generate_launchd_plist", lambda: "<plist>scratch</plist>")
        monkeypatch.setattr(gw, "_prepare_service_launcher", lambda *a, **k: pytest.fail("launcher prepared"))

        assert gateway_launchd.refresh_launchd_plist_if_needed() is False
        assert plist.read_bytes() == original

    def test_worker_kill_switch_blocks_direct_install(self, tmp_path, homes, monkeypatch):
        plist = tmp_path / "ai.hermes.gateway.plist"
        monkeypatch.setattr(gw, "get_launchd_plist_path", lambda: plist)
        monkeypatch.setattr(gw, "_launchctl_label_supervising_process", lambda label: False)
        monkeypatch.setattr(gw, "generate_launchd_plist", lambda: "<plist>scratch</plist>")
        monkeypatch.setattr(gw, "_prepare_service_launcher", lambda *a, **k: pytest.fail("launcher prepared"))
        monkeypatch.setattr(gateway_launchd.subprocess, "run", lambda *a, **k: pytest.fail("launchctl ran"))
        monkeypatch.setenv(INSTALL_DISABLED_ENV, "1")
        with pytest.raises(SystemExit):
            gateway_launchd.launchd_install(start_now=False)
        assert not plist.exists()


    def test_direct_install_refuses_a_scratch_home(self, tmp_path, homes, monkeypatch):
        plist = tmp_path / "ai.hermes.gateway.plist"
        monkeypatch.setattr(gw, "_native_service_homes", lambda: {homes.real.resolve()})
        monkeypatch.setattr(gw, "_home_owns_bare_service_name", lambda home: False)
        monkeypatch.setattr(gw, "get_launchd_plist_path", lambda: plist)
        monkeypatch.setattr(gw, "_launchctl_label_supervising_process", lambda label: False)
        monkeypatch.setattr(gw, "generate_launchd_plist", lambda: "<plist>scratch</plist>")
        monkeypatch.setattr(gw, "_prepare_service_launcher", lambda *a, **k: pytest.fail("launcher prepared"))
        monkeypatch.setattr(gateway_launchd.subprocess, "run", lambda *a, **k: pytest.fail("launchctl ran"))
        with pytest.raises(SystemExit):
            gateway_launchd.launchd_install(start_now=False)
        assert not plist.exists()

    def test_start_self_heal_refuses_a_scratch_home(self, tmp_path, homes, monkeypatch):
        # `gateway start` regenerates a missing plist: an implicit install, so it takes install's admission.
        plist = tmp_path / "ai.hermes.gateway.plist"
        monkeypatch.setattr(gw, "_native_service_homes", lambda: {homes.real.resolve()})
        monkeypatch.setattr(gw, "_home_owns_bare_service_name", lambda home: False)
        monkeypatch.setattr(gw, "get_launchd_plist_path", lambda: plist)
        monkeypatch.setattr(gw, "generate_launchd_plist", lambda: "<plist>scratch</plist>")
        monkeypatch.setattr(gw, "_prepare_service_launcher", lambda *a, **k: pytest.fail("launcher prepared"))
        monkeypatch.setattr(gateway_launchd, "_launchd_bootstrap_and_kickstart",
                            lambda *a, **k: pytest.fail("launchctl ran"))
        with pytest.raises(SystemExit):
            gateway_launchd.launchd_start()
        assert not plist.exists()


class TestMigration:
    def test_worker_kill_switch_refuses_before_any_service_is_removed(self, monkeypatch, tmp_path):
        from hermes_cli import gateway_migrate as gm
        monkeypatch.setenv(INSTALL_DISABLED_ENV, "1")
        for name in ("_remove_secondary_gateways", "_write_manifest", "_write_multiplex_flag", "_resume_target"):
            monkeypatch.setattr(gm, name, lambda *a, **k: pytest.fail("migration touched the host"))
        plan = SimpleNamespace(already_multiplexed=False, manifest={"version": 1}, blocked=False,
                               default_home=tmp_path)
        assert gm.apply_migration(plan) is False


class TestInstallCommand:
    @pytest.fixture
    def cli(self, tmp_path, monkeypatch):
        account = tmp_path / "account"
        installs = []
        monkeypatch.setattr(gw, "_native_service_homes", lambda: {(account / ".hermes").resolve()})
        monkeypatch.setattr(gw, "is_managed", lambda: False)
        monkeypatch.setattr(gw, "_guard_named_profile_under_multiplexer", lambda force=False: None)
        monkeypatch.setattr(gw, "_service_mgmt_blocked", lambda: False)
        monkeypatch.setattr(gw, "_service_backend", lambda: "systemd")
        monkeypatch.setattr(gw, "refuses_container_user_scope_install", lambda system: False)
        monkeypatch.setattr(gw, "_home_owns_bare_service_name", lambda home: False)
        monkeypatch.setattr(gw, "_is_service_installed", lambda: False)
        monkeypatch.setattr(gw, "get_systemd_unit_path", lambda system=False: tmp_path / "no-unit.service")
        monkeypatch.setattr(gw, "get_launchd_plist_path", lambda: tmp_path / "no-plist.plist")
        monkeypatch.setattr(gw, "_install_systemd_from_cli", lambda args, **kw: installs.append(args))
        return SimpleNamespace(account=account, installs=installs)

    @staticmethod
    def _args(force_unit_path=False):
        return SimpleNamespace(force=False, system=False, run_as_user=None, if_missing=False,
                               force_unit_path=force_unit_path)

    def test_scratch_home_is_refused(self, cli, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "srv-ci-scratch" / "profile"))
        with pytest.raises(SystemExit) as exc:
            gw._cmd_install(self._args())
        assert exc.value.code == 1
        assert cli.installs == []
        assert "--force-unit-path" in capsys.readouterr().out

    def test_scratch_home_installs_with_force_unit_path(self, cli, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "srv-ci-scratch" / "profile"))
        gw._cmd_install(self._args(force_unit_path=True))
        assert len(cli.installs) == 1

    @pytest.mark.parametrize("rel", [".hermes", ".hermes/profiles/coder"])
    def test_account_tree_homes_install(self, cli, monkeypatch, rel):
        home = cli.account / rel
        home.mkdir(parents=True)
        monkeypatch.setenv("HERMES_HOME", str(home))
        gw._cmd_install(self._args())
        assert len(cli.installs) == 1

    def test_same_named_unit_of_another_home_does_not_admit_a_scratch_home(self, cli, tmp_path, monkeypatch):
        # A host unit at this name pinning ANOTHER home made "a service is installed" true for every caller.
        other = cli.account / ".hermes"
        unit = tmp_path / "systemd" / "hermes-gateway.service"
        unit.parent.mkdir()
        unit.write_text(REAL_UNIT.format(home=other), encoding="utf-8")
        monkeypatch.setattr(gw, "get_systemd_unit_path", lambda system=False: unit)
        monkeypatch.setattr(gw, "_is_service_installed", lambda: True)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "srv-ci-scratch" / "profile"))
        with pytest.raises(SystemExit):
            gw._cmd_install(self._args())
        assert cli.installs == []

    def test_reinstall_of_a_unit_pinning_this_home_is_allowed(self, cli, tmp_path, monkeypatch):
        home = tmp_path / "srv-custom" / "home"
        home.mkdir(parents=True)
        unit = tmp_path / "systemd" / "hermes-gateway-abc.service"
        unit.parent.mkdir()
        unit.write_text(REAL_UNIT.format(home=home), encoding="utf-8")
        monkeypatch.setattr(gw, "get_systemd_unit_path", lambda system=False: unit)
        monkeypatch.setenv("HERMES_HOME", str(home))
        gw._cmd_install(self._args())
        assert len(cli.installs) == 1

    def test_worker_kill_switch_refuses_even_the_default_home(self, cli, monkeypatch):
        home = cli.account / ".hermes"
        home.mkdir(parents=True)
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setenv(INSTALL_DISABLED_ENV, "1")
        with pytest.raises(SystemExit):
            gw._cmd_install(self._args())
        assert cli.installs == []


def test_execute_code_children_keep_the_worker_kill_switch():
    from tools.code_execution_env import _HERMES_CHILD_ALLOWED
    assert INSTALL_DISABLED_ENV in _HERMES_CHILD_ALLOWED


_REPO = Path(gw.__file__).resolve().parents[1]


def _load_script(name: str):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, _REPO / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestChokepointLint:
    # Prism round 2 on #1740 @89400941 (c6776f3de251, e5692f755175, 38bb870fd733, feae905b4db1, c716b92b913e):
    # each shape below is an unguarded mutation the previous checker accepted.
    """``scripts/check_service_definition_writers.py`` (CI lint): every service-definition write/remove in
    the gateway modules is DOMINATED by ``assert_may_mutate`` — the call precedes the mutation on the same
    path, unconditionally. A call that is merely present (unreachable, conditional, or after the write)
    is the hole with one layer of paint (Apollo's send-back on #1740 @eb7f3ded)."""

    @pytest.fixture
    def guard(self):
        return _load_script("check_service_definition_writers")

    @pytest.fixture
    def scan(self, guard, tmp_path, monkeypatch):
        monkeypatch.setattr(guard, "ROOT", tmp_path)
        (tmp_path / "hermes_cli").mkdir()

        def _scan(body: str) -> list[str]:
            f = tmp_path / "hermes_cli" / "gateway_launchd.py"
            f.write_text(_IMPORT + body, encoding="utf-8")  # the chokepoint must be the owner module's binding
            return guard.scan_file(f)
        return _scan

    def test_the_shipped_gateway_modules_pass(self, guard):
        assert guard.main([]) == 0

    def test_a_naked_writer_is_flagged(self, scan):
        problems = scan(
            "def ok(plist_path):\n    assert_may_mutate(plist_path, 'x')\n    plist_path.write_text('a')\n"
            "def via_helper(plist_path):\n    ok(plist_path)\n    plist_path.unlink()\n"
            "def bad(unit_path):\n    unit_path.write_text('b')\n"
            "def worse(plist_path):\n    publish_service_definition(plist_path, 'b', prepare)\n"
            "def marker(path):\n    path.write_text('not a definition')\n")
        assert ["bad() mutates unit_path" in problems[0], "worse() mutates plist_path" in problems[1]] == [True, True]
        assert len(problems) == 2

    def test_an_unreachable_chokepoint_call_is_flagged(self, scan):
        """Apollo's mutation: `pass; if False: assert_may_mutate(...)` passed the presence check."""
        problems = scan(
            "def systemd_install(unit_path):\n    pass\n    if False:\n        assert_may_mutate(unit_path, 'x')\n"
            "    unit_path.write_text('b')\n")
        assert len(problems) == 1 and "systemd_install() mutates unit_path" in problems[0]

    def test_a_chokepoint_call_after_the_write_is_flagged(self, scan):
        problems = scan(
            "def systemd_install(unit_path):\n    unit_path.write_text('b')\n    assert_may_mutate(unit_path, 'x')\n")
        assert len(problems) == 1 and "systemd_install() mutates unit_path" in problems[0]

    def test_a_conditional_chokepoint_call_is_flagged(self, scan):
        problems = scan(
            "def systemd_install(unit_path, force):\n    if force:\n        assert_may_mutate(unit_path, 'x')\n"
            "    unit_path.write_text('b')\n")
        assert len(problems) == 1

    def test_a_swallowed_refusal_is_flagged(self, scan):
        """``try: assert_may_mutate(...) except ServiceMutationRefused: pass`` falls through to the write."""
        problems = scan(
            "def refresh(unit_path):\n    try:\n        assert_may_mutate(unit_path, 'x')\n"
            "    except ServiceMutationRefused:\n        pass\n    unit_path.write_text('b')\n")
        assert len(problems) == 1
        assert scan(
            "def refresh(unit_path):\n    try:\n        assert_may_mutate(unit_path, 'x')\n"
            "    except ServiceMutationRefused:\n        return False\n    unit_path.write_text('b')\n") == []

    def test_a_helper_that_can_return_before_the_chokepoint_does_not_guard(self, scan):
        """A callee counts only when its own body cannot leave before the chokepoint."""
        leaky = ("def _check(unit_path):\n    if not unit_path.exists():\n        return\n    assert_may_mutate(unit_path, 'x')\n"
                 "def remove(unit_path):\n    _check(unit_path)\n    unit_path.unlink()\n")
        assert len(scan(leaky)) == 1
        tight = ("def _check(unit_path):\n    from x import assert_may_mutate\n    assert_may_mutate(unit_path, 'x')\n"
                 "def remove(unit_path):\n    _check(unit_path)\n    unit_path.unlink()\n")
        assert scan(tight) == []

    def test_dominance_reaches_into_nested_blocks_and_closures(self, scan):
        """The live tree's shapes: a write nested under if/with after the chokepoint; a closure defined
        after it; a per-item admission loop whose refusals `continue`; an assignment of the returned home."""
        assert scan(
            "def install(unit_path):\n    home = assert_may_mutate(unit_path, 'x', install=True)\n"
            "    if unit_path.exists():\n        with lock():\n            unit_path.write_text('b')\n"
            "    def _later():\n        unit_path.unlink()\n    _later()\n") == []
        # Per-item admission in the SAME loop body as the item's removal is dominated.
        assert scan(
            "def remove_legacy(units):\n    def _remove_units(units):\n        for name, unit_path in units:\n"
            "            try:\n                assert_may_mutate(unit_path, 'remove')\n"
            "            except ServiceMutationRefused:\n                continue\n"
            "            unit_path.unlink()\n    _remove_units(units)\n") == []
        # ...and the same loop with the admission AFTER the removal is still a hole.
        assert len(scan(
            "def remove_legacy(units):\n    def _remove_units(units):\n        for name, unit_path in units:\n"
            "            unit_path.unlink()\n    _remove_units(units)\n    for name, path, sys_ in units:\n"
            "        assert_may_mutate(path, 'remove')\n")) == 1


def test_vendored_unit_parser_matches_the_fleet_lint():
    """``gateway_unit_parse`` carries ``unit_assignments`` / ``_unit_words`` / ``_env_file_vars`` VERBATIM
    from hermes-home ``scripts/lib/gateway_unit_lint.py`` (bd12fc94c3f6). The writers' ownership check and
    the fleet drift lint must read a unit identically; a drift on either side updates BOTH and this pin."""
    import ast
    import hashlib
    from hermes_cli import gateway_unit_parse
    src = Path(gateway_unit_parse.__file__).read_text(encoding="utf-8")
    segs = {n.name: ast.get_source_segment(src, n) for n in ast.walk(ast.parse(src))
            if isinstance(n, ast.FunctionDef)}
    joined = "\n".join(segs[k] for k in ("unit_assignments", "_unit_words", "_env_file_vars"))
    assert hashlib.sha256(joined.encode("utf-8")).hexdigest() == (
        "4db743407b9d1ef4e93342ce2fc2500c272fd58973a8d319d7a4ca4379dc429e")


class TestSpecifierHome:
    """Prism P1 b548fb4f89f3 (#1740): ``%h`` is the SERVICE MANAGER's home, never the caller's ``HOME``."""

    def test_user_unit_percent_h_uses_the_account_home_not_a_scratch_home(self, tmp_path, monkeypatch):
        import os
        import pwd
        account = pwd.getpwuid(os.getuid()).pw_dir
        scratch = tmp_path / "srv" / "scratch"
        monkeypatch.setenv("HOME", str(scratch))
        monkeypatch.setenv("HERMES_REAL_HOME", str(scratch))  # caller-controlled: must not steer %h either
        monkeypatch.setattr(Path, "home", staticmethod(lambda: scratch))
        unit = tmp_path / "user" / "hermes-gateway.service"
        unit.parent.mkdir()
        unit.write_text('[Service]\nEnvironment="HERMES_HOME=%h/.hermes"\n', encoding="utf-8")
        assert gw._hermes_home_pinned_by_unit(unit) == f"{account}/.hermes"
        from hermes_cli.gateway_service_owner import pinned_home
        assert pinned_home(unit) == f"{account}/.hermes"

    def test_system_unit_percent_h_is_the_system_manager_home(self, monkeypatch):
        import pwd
        from hermes_cli.gateway_unit_parse import manager_home_for_unit
        monkeypatch.setenv("HOME", "/srv/scratch")
        assert manager_home_for_unit(Path("/etc/systemd/system/hermes-gateway.service")) == pwd.getpwuid(0).pw_dir


class TestUnknownServiceUser:
    """CI slice 10 on eb7f3ded: an unknown --run-as-user crashed the ownership check with a bare
    ValueError before the install's own handling; an unknown account is not a foreign home."""

    def test_unknown_run_as_user_does_not_crash_the_chokepoint(self, monkeypatch, tmp_path):
        seen = {}
        monkeypatch.setattr(gw, "_require_root_for_system_service", lambda action: None)
        monkeypatch.setattr(gw, "get_systemd_unit_path", lambda system=False: tmp_path / "u.service")

        def _identity(run_as_user=None):
            raise ValueError(f"Unknown user: {run_as_user}")

        monkeypatch.setattr(gw, "_system_service_identity", _identity)

        class _Stop(Exception):
            pass

        def _chokepoint(path, action, pinned, **kw):
            seen["pinned"] = pinned
            raise _Stop

        monkeypatch.setattr("hermes_cli.gateway_service_owner.assert_may_mutate", _chokepoint)
        with pytest.raises(_Stop):
            gw.systemd_install(system=True, run_as_user="nosuchuser-xyz", non_interactive=True)
        assert seen["pinned"] == gw._service_home_for_unit(tmp_path / "u.service", True)


_IMPORT = "from hermes_cli.gateway_service_owner import assert_may_mutate\n"


@pytest.mark.parametrize("src", [
    # c6776f3de251 / e5692f755175: an admission loop that `continue`s past refusals, then removes EVERY unit.
    "def remove_legacy(units):\n    for name, path, sys_ in units:\n        try:\n"
    "            assert_may_mutate(path, 'remove')\n        except ServiceMutationRefused:\n            continue\n"
    "    def _remove_units(units):\n        for name, unit_path in units:\n            unit_path.unlink()\n"
    "    _remove_units(units)\n",
    # ...and a loop that may run zero times dominates nothing after it.
    "def f(unit_path, items):\n    for i in items:\n        assert_may_mutate(unit_path, 'x')\n    unit_path.unlink()\n",
    # 38bb870fd733: calling an async / generator helper runs none of its body.
    "async def _check(unit_path):\n    assert_may_mutate(unit_path, 'x')\n"
    "def remove(unit_path):\n    _check(unit_path)\n    unit_path.unlink()\n",
    "def _check(unit_path):\n    assert_may_mutate(unit_path, 'x')\n    yield\n"
    "def remove(unit_path):\n    _check(unit_path)\n    unit_path.unlink()\n",
    # feae905b4db1: an attribute call never resolves to the same-file guarded helper / the chokepoint.
    "def check(unit_path):\n    assert_may_mutate(unit_path, 'x')\n"
    "def remove(obj, unit_path):\n    obj.check(unit_path)\n    unit_path.unlink()\n",
    "def remove(obj, unit_path):\n    obj.assert_may_mutate(unit_path)\n    unit_path.unlink()\n",
    # c716b92b913e: a `finally: return` swallows the refusal the handler re-raised.
    "def _check(unit_path):\n    try:\n        assert_may_mutate(unit_path, 'x')\n    except Exception:\n        raise\n"
    "    finally:\n        return\n"
    "def write(unit_path):\n    _check(unit_path)\n    unit_path.write_text('b')\n",
], ids=["admission-loop-then-remove-all", "zero-trip-loop", "async-helper", "generator-helper",
        "attribute-helper", "attribute-chokepoint", "finally-return"])
def test_chokepoint_lint_rejects_round2_bypasses(tmp_path, src):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "csdw", Path(__file__).resolve().parents[2] / "scripts" / "check_service_definition_writers.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert len(mod._Scanner(_IMPORT + src, "x.py").problems()) == 1


def test_chokepoint_lint_requires_the_real_binding(tmp_path):
    """A local name ``assert_may_mutate`` that is not the owner module's import guards nothing."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "csdw", Path(__file__).resolve().parents[2] / "scripts" / "check_service_definition_writers.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    body = "def w(unit_path):\n    assert_may_mutate(unit_path, 'x')\n    unit_path.unlink()\n"
    assert mod._Scanner(_IMPORT + body, "x.py").problems() == []
    assert len(mod._Scanner("def assert_may_mutate(*a):\n    pass\n" + body, "x.py").problems()) == 1
    assert len(mod._Scanner(body, "x.py").problems()) == 1


def test_percent_h_ignores_the_callers_home_variables(tmp_path, monkeypatch):
    """Prism P1 168c0ec5a75d: with HERMES_REAL_HOME unset and HOME=/srv/scratch, %h is still the account's
    passwd home (the user manager of this uid), never the caller's HOME."""
    import pwd
    import os
    monkeypatch.delenv("HERMES_REAL_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "srv-scratch"))
    unit = tmp_path / "user" / "hermes-gateway.service"
    unit.parent.mkdir()
    unit.write_text('[Service]\nEnvironment="HERMES_HOME=%h/.hermes"\n', encoding="utf-8")
    assert gw._hermes_home_pinned_by_unit(unit) == pwd.getpwuid(os.getuid()).pw_dir + "/.hermes"


def test_quoted_environment_file_is_ignored_like_systemd(tmp_path):
    """Prism 3f8c219b4168 (false): systemd passes EnvironmentFile='s raw rvalue to path_simplify_and_warn
    (PATH_CHECK_ABSOLUTE, load-fragment.c config_parse_unit_env_file) without unquoting, so a quoted path is
    not absolute and the directive is IGNORED; the file never overrides the fragment. The parser agrees."""
    env_file = tmp_path / "gw.env"
    env_file.write_text("HERMES_HOME=/srv/b\n", encoding="utf-8")
    unit = tmp_path / "u.service"
    unit.write_text(f'[Service]\nEnvironment=HERMES_HOME=/srv/a\nEnvironmentFile="{env_file}"\n', encoding="utf-8")
    assert gw._hermes_home_pinned_by_unit(unit) == "/srv/a"


class TestDropInsDecideTheOwner:
    """Prism 4858f713d757 (#1740 @89400941): the owner is the EFFECTIVE HERMES_HOME, fragment plus drop-ins.
    A fragment pinning A with a drop-in repinning B is B's unit; reading the fragment alone let A rewrite or
    remove B's running gateway and refused B."""

    def test_dropin_repin_wins(self, tmp_path):
        unit = tmp_path / "user" / "hermes-gateway.service"
        (unit.parent / "hermes-gateway.service.d").mkdir(parents=True)
        unit.write_text(REAL_UNIT.format(home="/srv/a"), encoding="utf-8")
        (unit.parent / "hermes-gateway.service.d" / "10-home.conf").write_text(
            '[Service]\nEnvironment="HERMES_HOME=/srv/b"\n', encoding="utf-8")
        assert gw._hermes_home_pinned_by_unit(unit) == "/srv/b"

    def test_dropins_apply_in_basename_order_and_prefix_dirs_count(self, tmp_path):
        unit = tmp_path / "user" / "hermes-gateway.service"
        for d in ("hermes-gateway.service.d", "hermes-.service.d", "service.d"):
            (unit.parent / d).mkdir(parents=True)
        unit.write_text(REAL_UNIT.format(home="/srv/a"), encoding="utf-8")
        (unit.parent / "hermes-gateway.service.d" / "10-x.conf").write_text(
            "[Service]\nEnvironment=HERMES_HOME=/srv/b\n", encoding="utf-8")
        (unit.parent / "hermes-.service.d" / "20-y.conf").write_text(
            "[Service]\nEnvironment=HERMES_HOME=/srv/c\n", encoding="utf-8")
        (unit.parent / "service.d" / "05-z.conf").write_text(
            "[Service]\nEnvironment=HERMES_HOME=/srv/z\n", encoding="utf-8")
        assert gw._hermes_home_pinned_by_unit(unit) == "/srv/c"

    def test_non_conf_files_are_ignored(self, tmp_path):
        unit = tmp_path / "user" / "hermes-gateway.service"
        (unit.parent / "hermes-gateway.service.d").mkdir(parents=True)
        unit.write_text(REAL_UNIT.format(home="/srv/a"), encoding="utf-8")
        (unit.parent / "hermes-gateway.service.d" / "10-home.conf.bak").write_text(
            "[Service]\nEnvironment=HERMES_HOME=/srv/b\n", encoding="utf-8")
        assert gw._hermes_home_pinned_by_unit(unit) == "/srv/a"

    def test_dropin_user_is_the_service_user(self, tmp_path):
        unit = tmp_path / "user" / "hermes-gateway.service"
        (unit.parent / "hermes-gateway.service.d").mkdir(parents=True)
        unit.write_text("[Service]\nUser=alice\n", encoding="utf-8")
        (unit.parent / "hermes-gateway.service.d" / "10-user.conf").write_text("[Service]\nUser=bob\n",
                                                                                  encoding="utf-8")
        assert gw._read_systemd_user_from_unit(unit) == "bob"

    def test_install_refuses_the_fragment_home_when_a_dropin_repins(self, systemd_unit, homes):
        """The scratch caller matches the FRAGMENT's pin; the drop-in makes the unit the real home's."""
        systemd_unit.path.write_text(REAL_UNIT.format(home=homes.scratch), encoding="utf-8")
        dropins = systemd_unit.path.parent / "hermes-gateway.service.d"
        dropins.mkdir()
        (dropins / "50-home.conf").write_text(f'[Service]\nEnvironment="HERMES_HOME={homes.real}"\n',
                                              encoding="utf-8")
        before = systemd_unit.path.read_text(encoding="utf-8")
        with pytest.raises(SystemExit):
            gw.systemd_install(force=True, non_interactive=True)
        assert systemd_unit.path.read_text(encoding="utf-8") == before


# ---- upstream cases (#135340 and the temp-home guard that moved here from test_gateway_service.py)
UNIT = (
    "[Service]\n"
    "ExecStart=/home/someone/.hermes/hermes-agent/.hermes/bin/hermes gateway run\n"
    "WorkingDirectory={home}\n"
    'Environment="HERMES_HOME={home}"\n'
)


@pytest.fixture
def unit(tmp_path, monkeypatch):
    real = tmp_path / "account" / ".hermes"
    scratch = tmp_path / "scratch" / "fakehome" / ".hermes"
    real.mkdir(parents=True)
    scratch.mkdir(parents=True)
    path = tmp_path / "systemd" / "hermes-gateway.service"
    path.parent.mkdir()
    path.write_text(UNIT.format(home=real), encoding="utf-8")
    calls = []
    # The temp-root guard only sees homes under a temp dir; scratch homes elsewhere are what slipped past.
    monkeypatch.setattr(gateway_service_owner, "refuse_temp_home_service_write", lambda definition, kind: False)
    monkeypatch.setattr(gw, "get_systemd_unit_path", lambda system=False: path)
    monkeypatch.setattr(gw, "systemd_unit_is_current", lambda system=False: False)
    monkeypatch.setattr(gw, "_retire_hermes_replace_dropin", lambda system=False: False)
    monkeypatch.setattr(gw, "_prepare_service_launcher", lambda system=False, run_as_user=None: None)
    monkeypatch.setattr(gw, "generate_systemd_unit", lambda system=False, run_as_user=None: "ExecStart=new\n")
    monkeypatch.setattr(gw, "_run_systemctl", lambda args, **kw: calls.append(tuple(args)) or
                        SimpleNamespace(returncode=0, stdout="", stderr=""))
    return SimpleNamespace(path=path, real=real, scratch=scratch, calls=calls,
                           original=path.read_text(encoding="utf-8"))


def test_refresh_from_another_home_leaves_the_unit_untouched(unit, monkeypatch, capsys):
    monkeypatch.setenv("HERMES_HOME", str(unit.scratch))
    assert gw.refresh_systemd_unit_if_needed(system=False) is False
    assert unit.path.read_text(encoding="utf-8") == unit.original
    assert ("daemon-reload",) not in unit.calls
    assert "Refusing to rewrite" in capsys.readouterr().out


def test_refresh_from_the_pinned_home_still_rewrites_a_stale_unit(unit, monkeypatch):
    monkeypatch.setattr(gw, "PROJECT_ROOT", Path("/home/someone/.hermes/hermes-agent"))  # the install the unit starts
    monkeypatch.setenv("HERMES_HOME", str(unit.real))
    assert gw.refresh_systemd_unit_if_needed(system=False) is True
    assert unit.path.read_text(encoding="utf-8") == "ExecStart=new\n"
    assert ("daemon-reload",) in unit.calls


class TestTempHomeServiceDefinitionGuard:
    """temp_home_in_service_definition() — structural temp-dir detection."""

    def test_detects_tmp_home_in_systemd_unit(self):
        unit = '[Service]\nEnvironment="HERMES_HOME=/tmp/hermes-e2e-41264"\n'
        assert (
            gateway_service_owner.temp_home_in_service_definition(unit)
            == "/tmp/hermes-e2e-41264"
        )

    def test_detects_tempdir_env_home(self, monkeypatch, tmp_path):
        import tempfile as _tempfile

        monkeypatch.setattr(_tempfile, "gettempdir", lambda: str(tmp_path))
        unit = f'[Service]\nEnvironment="HERMES_HOME={tmp_path}/hermes-home"\n'
        assert gateway_service_owner.temp_home_in_service_definition(unit) is not None
