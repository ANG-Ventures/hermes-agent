"""A gateway service file that cannot be written must not take the gateway down or damage the file (t_b42acf0c).

``hermes update`` unloads the launchd job before it moves the checkout and loads it again afterwards; that load first
rewrites a stale plist. With the plist locked (``chflags uchg``) the write raised, nothing loaded the job, and the
gateway stayed down. A full disk was worse: the file was truncated in place, so the old definition was gone too.
"""
import errno
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import gateway as gw
from hermes_cli import (
    gateway_launchd, gateway_service_file, gateway_service_owner, update_cmd_fleet, update_cmd_posix_pause,
    update_launch_files,
)

posix = pytest.mark.platforms("posix")
LABEL = "ai.hermes.gateway"
OLD, NEW = "<old/>", "<new/>"
OLD_UNIT = "[Service]\nExecStart=/home/u/.hermes/bin/hermes gateway run\nRestartSec=30\n"
NEW_UNIT = OLD_UNIT.replace("RestartSec=30", "RestartSec=5")
ADVICE = {"locked": "Unlock it (`", "read-only": "writable", "read-only-mount": "writable", "disk-full": "Free disk space",
          "launcher-disk-full": "disk is not full"}
UNIT_REASONS = [pytest.param(reason, marks=posix) for reason in ADVICE]
REASONS = [*UNIT_REASONS, pytest.param("uchg", marks=pytest.mark.platforms("macos"))]


@pytest.fixture
def break_writes(monkeypatch):
    """``break_writes(path, reason)``: from now on *path* cannot be replaced, for *reason*."""
    undo = []

    def apply(path, reason):
        real_open, real_fsync = os.open, os.fsync
        if reason == "uchg":
            os.chflags(path, stat.UF_IMMUTABLE)
            undo.append(lambda: os.chflags(path, 0))
        elif reason == "read-only":
            path.chmod(0o444)
            if os.access(path, os.W_OK):
                pytest.skip("this account writes read-only files")
        elif reason == "disk-full":
            def fsync(fd):
                raise OSError(errno.ENOSPC, "No space left on device")
            monkeypatch.setattr(os, "fsync", fsync)
            undo.append(lambda: monkeypatch.setattr(os, "fsync", real_fsync))
        elif reason == "launcher-disk-full":
            def launcher(**_kw):
                raise OSError("the launcher commands in /x/.hermes/bin could not be written")
            monkeypatch.setattr(gw, "_prepare_service_launcher", launcher)
        else:
            code = errno.EPERM if reason == "locked" else errno.EROFS

            def refuse(target, flags, *args, **kw):
                if flags & (os.O_WRONLY | os.O_RDWR) and Path(target).parent == path.parent:
                    raise OSError(code, os.strerror(code), str(target))
                return real_open(target, flags, *args, **kw)
            monkeypatch.setattr(os, "open", refuse)
    yield apply
    for step in undo:
        step()


def _assert_reported(out, path, reason):
    lines = [line for line in out.splitlines() if "Could not write" in line]
    assert len(lines) == 1 and str(path) in lines[0], out
    assert ADVICE.get(reason, "chflags nouchg") in lines[0]


def _no_leftovers(path):
    return [p.name for p in path.parent.iterdir()] == [path.name]


# ---------------------------------------------------------------- the writer
@posix
@pytest.mark.parametrize("step", ["open", "write", "fsync", "replace"])
@pytest.mark.parametrize("installed", [True, False])
def test_a_disk_that_fills_at_any_step_leaves_the_folder_as_it_was(tmp_path, monkeypatch, step, installed):
    path = tmp_path / "units" / "hermes-gateway.service"
    path.parent.mkdir()
    if installed:
        path.write_text(OLD_UNIT, encoding="utf-8")
    full = OSError(errno.ENOSPC, "No space left on device")

    class Full:
        def __init__(self, fd, mode):
            self.fd = fd

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            os.close(self.fd)

        def write(self, data):
            os.write(self.fd, data[:3])
            raise full

    def fail(*_a, **_k):
        raise full
    if step == "open":
        real = os.open
        monkeypatch.setattr(os, "open", lambda p, flags, *a, **k: fail() if flags & os.O_CREAT else real(p, flags, *a, **k))
    elif step == "write":
        monkeypatch.setattr(os, "fdopen", Full)
    else:
        monkeypatch.setattr(os, step, fail)

    with pytest.raises(gateway_service_file.ServiceFileWriteError, match="Free disk space"):
        gateway_service_file.publish_service_definition(path, NEW_UNIT, lambda: None)

    monkeypatch.undo()
    assert [p.name for p in path.parent.iterdir()] == ([path.name] if installed else [])
    assert not installed or path.read_text(encoding="utf-8") == OLD_UNIT


@posix
def test_the_writer_keeps_mode_and_link_and_never_replaces_a_device(tmp_path):
    real, link = tmp_path / "real.service", tmp_path / "hermes-gateway.service"
    real.write_text(OLD_UNIT, encoding="utf-8")
    real.chmod(0o640)
    link.symlink_to(real)
    gateway_service_file.write_service_file(link, NEW_UNIT.encode())
    assert link.is_symlink() and real.read_text(encoding="utf-8") == NEW_UNIT
    assert stat.S_IMODE(real.stat().st_mode) == 0o640

    masked = tmp_path / "masked.service"  # `systemctl mask`; as root a rename would replace /dev/null itself
    masked.symlink_to("/dev/null")
    with pytest.raises(OSError, match="not a regular file"):
        gateway_service_file.write_service_file(masked, NEW_UNIT.encode())
    assert stat.S_ISCHR(os.stat("/dev/null").st_mode)


@posix
@pytest.mark.parametrize("installed, final", [(0o600, 0o600), (0o640, 0o640), (None, 0o644)])
def test_the_temp_file_is_never_wider_than_the_file_it_replaces(tmp_path, monkeypatch, installed, final):
    """Read at every step on disk: the text can hold a private ``Environment=`` line."""
    path = tmp_path / "hermes-gateway.service"
    if installed is not None:
        path.write_text(OLD_UNIT, encoding="utf-8")
        path.chmod(installed)
    seen = []

    def watch(name):
        real = getattr(os, name)

        def step(*args, **kw):
            result = real(*args, **kw)
            seen.extend(stat.S_IMODE(p.stat().st_mode) for p in tmp_path.glob(".*.tmp"))
            return result
        monkeypatch.setattr(os, name, step)
    for name in ("open", "fdopen", "fstat", "chmod", "fsync"):
        watch(name)
    before = os.umask(0o022)
    try:
        gateway_service_file.write_service_file(path, NEW_UNIT.encode())
        assert os.umask(0o022) == 0o022, "the writer left the umask as it was"
    finally:
        os.umask(before)
    assert seen[0] & ~(installed or 0o600) == 0 and all(mode & ~final == 0 for mode in seen), [oct(m) for m in seen]
    assert stat.S_IMODE(path.stat().st_mode) == final and path.read_text(encoding="utf-8") == NEW_UNIT


# ---------------------------------------------------------------- launchd
@pytest.fixture
def launchd(tmp_path, monkeypatch):
    """launchd with one job and a stale plist. ``loaded`` is the definition it runs, None while unloaded."""
    plist = tmp_path / "LaunchAgents" / f"{LABEL}.plist"
    plist.parent.mkdir()
    plist.write_text(OLD, encoding="utf-8")
    job = SimpleNamespace(plist=plist, loaded=OLD, calls=[])

    def run(cmd, *_a, check=False, **_k):
        """launchctl's answers: EIO for a bootstrap of a loaded job or a damaged file, 113 for an unloaded job."""
        job.calls.append(cmd[1])
        code = 0
        if cmd[1] == "bootout":
            job.loaded = None
        elif cmd[1] == "bootstrap":
            text = Path(cmd[3]).read_text(encoding="utf-8")
            code = 0 if job.loaded is None and text in (OLD, NEW) else 5
            job.loaded = job.loaded if code else text
        elif cmd[1] == "kickstart" and job.loaded is None:
            code = 113
        if code and check:
            raise subprocess.CalledProcessError(code, cmd)
        return SimpleNamespace(returncode=code, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(gw, "_launchctl_bootstrap",
                        lambda domain, path, _label, **_k: run(["launchctl", "bootstrap", domain, str(path)], check=True))
    monkeypatch.setattr(gw, "get_launchd_plist_path", lambda: plist)
    monkeypatch.setattr(gw, "generate_launchd_plist", lambda: NEW)
    monkeypatch.setattr(gw, "launchd_plist_is_current", lambda: plist.read_text(encoding="utf-8") == NEW)
    monkeypatch.setattr(gw, "get_launchd_label", lambda: LABEL)
    monkeypatch.setattr(gw, "_launchd_domain", lambda: "gui/501")
    monkeypatch.setattr(gw, "_wait_for_launchd_service_pid", lambda *a, **k: job.loaded is not None)
    monkeypatch.setattr(gw, "_locate_launchd_gateway_service", lambda label: (None, None))
    monkeypatch.setattr(gw, "_refuse_foreign_service_overwrite", lambda *a, **k: False)
    monkeypatch.setattr(gw, "_service_definition_is_protected", lambda *a, **k: False)
    monkeypatch.setattr(gw, "_prepare_service_launcher", lambda **k: None)
    monkeypatch.setattr(gateway_service_owner, "assert_may_mutate", lambda *a, **k: None)
    monkeypatch.setattr(gateway_service_owner, "refuse_service_write", lambda *a, **k: False)
    monkeypatch.setattr(gateway_service_owner, "refuse_foreign_launchd_plist", lambda *a: None)
    monkeypatch.setattr("gateway.status.get_running_pid", lambda: None)
    monkeypatch.setattr(gw, "_wait_for_api_server_port_free", lambda: None)
    for module in (gw, gateway_launchd):  # a rewrite that wrongly succeeds fails here, not after minutes of retries
        monkeypatch.setattr(module, "_launchd_reload_budget", lambda: 0.1)
    monkeypatch.setattr(gw, "_launchctl_label_supervising_process", lambda label: False)
    monkeypatch.setattr(gw, "_launchctl_supervised_pid", lambda label: None)
    monkeypatch.setattr(gw, "_spawn_detached_gateway", lambda *a, **k: pytest.fail("a detached gateway was started"))
    return job


def _launchd_untouched(launchd):
    assert launchd.plist.read_text(encoding="utf-8") == OLD and _no_leftovers(launchd.plist)
    assert launchd.loaded == OLD
    assert not gw._launchd_unsupported_marker_exists()
    assert not gateway_launchd._launchd_reload_pending_path().exists()


@pytest.mark.parametrize("reason", REASONS)
def test_update_loads_the_old_plist_again(launchd, break_writes, capsys, reason):
    with subprocess.Popen(["true"]) as gone:
        gone.wait()
    job = {"kind": "launchd", "label": LABEL, "domain": "gui/501", "plist": str(launchd.plist), "pid": gone.pid}
    update_cmd_posix_pause._stop_job(job)
    assert launchd.loaded is None, "premise: the update unloaded the job"
    break_writes(launchd.plist, reason)

    update_cmd_posix_pause._start_job(job)

    _launchd_untouched(launchd)
    _assert_reported(capsys.readouterr().out, launchd.plist, reason)


@pytest.mark.parametrize("reason", REASONS)
@pytest.mark.parametrize("loaded", [OLD, None], ids=["loaded", "unloaded"])
@pytest.mark.parametrize("verb", ["launchd_restart", "launchd_start"])
def test_restart_and_start_go_on_with_the_old_plist(launchd, break_writes, capsys, verb, loaded, reason):
    launchd.loaded = loaded
    break_writes(launchd.plist, reason)
    getattr(gw, verb)()
    _launchd_untouched(launchd)
    assert "kickstart" in launchd.calls
    if loaded:  # a bootstrap of a loaded job fails EIO, which used to read as "launchd is unsupported here"
        assert "bootstrap" not in launchd.calls and "bootout" not in launchd.calls
    _assert_reported(capsys.readouterr().out, launchd.plist, reason)


@pytest.mark.parametrize("reason", REASONS)
@pytest.mark.parametrize("force", [False, True])
def test_a_launchd_install_that_cannot_write_exits_1_and_keeps_the_job(launchd, break_writes, capsys, force, reason):
    break_writes(launchd.plist, reason)
    with pytest.raises(SystemExit) as exc:
        gw.launchd_install(force=force)
    assert exc.value.code == 1
    _launchd_untouched(launchd)
    out = capsys.readouterr().out
    _assert_reported(out, launchd.plist, reason)
    assert "--force" not in out  # it would fail the same way


@posix
def test_start_with_a_missing_plist_leaves_no_half_file(launchd, break_writes, capsys):
    launchd.plist.unlink()
    launchd.loaded = None
    break_writes(launchd.plist, "disk-full")
    with pytest.raises(SystemExit) as exc:
        gw.launchd_start()
    assert exc.value.code == 1 and list(launchd.plist.parent.iterdir()) == [] and launchd.calls == []
    out = capsys.readouterr().out
    assert "no service definition was written" in out and "Free disk space" in out


# ---------------------------------------------------------------- systemd
@pytest.fixture
def systemd(tmp_path, monkeypatch):
    """One installed, stale user unit; ``calls`` are the systemctl verbs that ran."""
    unit = tmp_path / "systemd" / "hermes-gateway.service"
    unit.parent.mkdir()
    unit.write_text(OLD_UNIT, encoding="utf-8")
    state = SimpleNamespace(unit=unit, calls=[])

    def systemctl(args, **_k):
        state.calls.append(args[0])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(gw, "PROJECT_ROOT", Path("/home/u"))  # the install both units start
    monkeypatch.delenv("HERMES_DISABLE_SERVICE_UNIT_REFRESH", raising=False)
    monkeypatch.setattr(gw, "get_systemd_unit_path", lambda system=False: unit)
    monkeypatch.setattr(gw, "generate_systemd_unit", lambda system=False, run_as_user=None: NEW_UNIT)
    monkeypatch.setattr(gw, "_prepare_service_launcher", lambda **k: None)
    monkeypatch.setattr(gw, "_run_systemctl", systemctl)
    monkeypatch.setattr(gw, "_systemd_scope_preamble", lambda action, system, **_k: system)
    monkeypatch.setattr(gw, "_systemd_main_pid", lambda system=False: None)
    monkeypatch.setattr(gw, "_recover_pending_systemd_restart", lambda **_k: False)
    monkeypatch.setattr(gw, "_wait_for_systemd_service_restart", lambda **_k: True)
    monkeypatch.setattr(gw, "_ensure_linger_enabled", lambda *a, **k: True)
    monkeypatch.setattr(gw, "has_legacy_hermes_units", lambda: False)
    monkeypatch.setattr(gateway_service_owner, "refuse_service_write", lambda *a, **k: False)
    monkeypatch.setattr(gateway_service_owner, "refuse_foreign_systemd_unit", lambda *a: None)
    monkeypatch.setattr(gateway_service_owner, "assert_may_mutate", lambda *a, **k: None)
    monkeypatch.setattr(gateway_service_owner, "definition_belongs_to_home", lambda *a: True)
    monkeypatch.setattr("gateway.status.get_running_pid", lambda *a, **k: None)
    return state


def _unit_untouched(systemd):
    assert systemd.unit.read_text(encoding="utf-8") == OLD_UNIT and _no_leftovers(systemd.unit)
    assert "daemon-reload" not in systemd.calls


@pytest.mark.parametrize("reason", UNIT_REASONS)
@pytest.mark.parametrize("verb", ["start", "restart"])
def test_systemd_start_and_restart_go_on_with_the_old_unit(systemd, break_writes, capsys, verb, reason):
    break_writes(systemd.unit, reason)
    getattr(gw, f"systemd_{verb}")()
    _unit_untouched(systemd)
    assert systemd.calls[-1] == verb
    _assert_reported(capsys.readouterr().out, systemd.unit, reason)


@pytest.mark.parametrize("reason", UNIT_REASONS)
def test_restart_all_starts_the_gateway_it_stopped(systemd, break_writes, monkeypatch, reason):
    monkeypatch.setattr(gw, "_installed_service_kind", lambda *a: "systemd")
    monkeypatch.setattr(gw, "_installed_service_kind_for", lambda *a: "systemd")
    monkeypatch.setattr(gw, "_mark_planned_stop", lambda *a, **k: None)
    monkeypatch.setattr(gw, "kill_gateway_processes", lambda **k: 0)
    monkeypatch.setattr(gw, "_wait_for_gateway_exit", lambda **k: None)
    monkeypatch.setattr(gw, "_wait_for_api_server_port_free", lambda: None)
    monkeypatch.setattr(gw, "_discard_dead_host_record", lambda: None)
    break_writes(systemd.unit, reason)
    gw._restart_all_as_host(None, False)
    _unit_untouched(systemd)
    assert systemd.calls == ["stop", "start"]


@pytest.mark.parametrize("reason", UNIT_REASONS)
@pytest.mark.parametrize("force", [False, True])
def test_a_systemd_install_that_cannot_write_exits_1(systemd, break_writes, capsys, force, reason):
    break_writes(systemd.unit, reason)
    with pytest.raises(SystemExit) as exc:
        gw.systemd_install(force=force, non_interactive=True)
    assert exc.value.code == 1 and systemd.calls == []
    _unit_untouched(systemd)
    out = capsys.readouterr().out
    _assert_reported(out, systemd.unit, reason)
    assert "✓" not in out


@pytest.fixture
def dropin(systemd):
    """The ``--replace`` drop-in an older Hermes wrote beside the stale unit."""
    path = systemd.unit.parent / f"{systemd.unit.name}.d" / "20-replace.conf"
    path.parent.mkdir()
    path.write_text("# Added to end the gateway respawn storm\n[Service]\nExecStart=\nExecStart=x --replace\n", encoding="utf-8")
    return path


@pytest.mark.parametrize("reason", UNIT_REASONS)
@pytest.mark.parametrize("verb", ["start", "restart"])
def test_a_unit_that_cannot_be_written_keeps_its_replace_dropin(systemd, dropin, break_writes, capsys, verb, reason):
    """The old unit goes on with everything it ran with: the drop-in can be what makes it start."""
    before = dropin.read_bytes()
    break_writes(systemd.unit, reason)
    getattr(gw, f"systemd_{verb}")()
    assert dropin.read_bytes() == before and systemd.unit.read_text(encoding="utf-8") == OLD_UNIT
    assert "daemon-reload" not in systemd.calls and systemd.calls[-1] == verb
    out = capsys.readouterr().out
    _assert_reported(out, systemd.unit, reason)
    assert "Removed" not in out


@posix
@pytest.mark.parametrize("refused", [False, True])
def test_the_replace_dropin_goes_after_the_unit_is_written_or_kept_on_purpose(systemd, dropin, monkeypatch, refused):
    monkeypatch.setattr(gw, "_refuse_foreign_service_overwrite", lambda *a, **k: refused)
    assert gw.refresh_systemd_unit_if_needed() is not refused
    assert not dropin.exists() and systemd.calls[-1] == "daemon-reload"
    assert systemd.unit.read_text(encoding="utf-8") == (OLD_UNIT if refused else NEW_UNIT)


@posix
def test_a_replace_dropin_that_cannot_be_removed_does_not_stop_a_restart(systemd, dropin, monkeypatch, capsys):
    def unlink(self, *a, **k):
        raise PermissionError(errno.EPERM, "Operation not permitted", str(self))
    monkeypatch.setattr(Path, "unlink", unlink)
    gw.systemd_restart()
    assert systemd.calls[0] == "daemon-reload" and systemd.calls[-1] == "restart"
    assert systemd.unit.read_text(encoding="utf-8") == NEW_UNIT and dropin.exists()
    out = capsys.readouterr().out
    assert str(dropin) in out and "20-replace.conf is unchanged" in out


# ---------------------------------------------------------------- the update's own steps
@posix
def test_the_updates_launch_file_step_records_the_failure_as_owed(systemd, break_writes, monkeypatch, capsys):
    monkeypatch.setattr("hermes_cli.update_receipt._profile_homes", lambda: [("default", gw.get_hermes_home())])
    monkeypatch.setattr("hermes_cli.update_fleet_scope.update_scope_homes", lambda: {gw.get_hermes_home().resolve()})
    monkeypatch.setattr(update_launch_files, "_refreshers",
                        lambda: [("systemd user unit", update_launch_files._refresh_systemd_user_unit)])
    monkeypatch.setattr(update_launch_files, "_owned_by_this_checkout", lambda kind: True)
    monkeypatch.setattr(update_launch_files.os, "geteuid", lambda: 1000)
    break_writes(systemd.unit, "disk-full")
    update_launch_files.refresh_launch_files()
    _unit_untouched(systemd)
    out = capsys.readouterr().out
    assert "Free disk space" in out and "follow-up 'launch_files' did not finish" in out


@posix
def test_the_launchd_launch_file_step_raises_for_its_follow_up(launchd, break_writes):
    break_writes(launchd.plist, "disk-full")
    with pytest.raises(gateway_service_file.ServiceFileWriteError, match="Free disk space"):
        gateway_launchd.refresh_unloaded_launchd_plist()
    _launchd_untouched(launchd)


@posix
def test_the_updates_unit_repair_does_not_stop_the_start_that_follows_it(systemd, break_writes, monkeypatch):
    """``_start_unit`` repairs an old system unit, then starts it: a raise here left it stopped."""
    monkeypatch.setattr(gw, "_SYSTEM_UNIT_DIR", systemd.unit.parent)
    monkeypatch.setattr(gw, "get_service_name", lambda: "hermes-gateway")
    monkeypatch.setattr(gw.gateway_service_writes, "account_to_regenerate", lambda path: "u")
    monkeypatch.setattr(gw, "systemd_unit_is_current", lambda system=False: False)
    monkeypatch.setattr(gateway_service_owner, "unit_belongs_to_caller", lambda *a: True)
    monkeypatch.setattr(gw, "_refuse_foreign_service_overwrite", lambda *a, **k: False)
    monkeypatch.setattr(update_cmd_fleet, "_needs_sudo", lambda scope: False)
    monkeypatch.setattr("hermes_cli.update_cmd_commit.past_commit_point", lambda: False)
    break_writes(systemd.unit, "disk-full")
    update_cmd_fleet._repair_unit_without_fatal_exit_park("hermes-gateway", "system")
    _unit_untouched(systemd)
