"""A gateway service file that cannot be written must not take the gateway down or damage the file (t_b42acf0c).

``hermes update`` unloads the launchd job before it moves the checkout and loads it again afterwards; that load first
rewrites a stale plist. With the plist locked (``chflags uchg``) the write raised, nothing loaded the job, and the
gateway stayed down. A full disk was worse: the file was truncated in place, so the old definition was gone too.
"""
import errno
import json
import os
import platform
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import gateway as gw
from hermes_cli import (
    gateway_launchd, gateway_service_file, gateway_service_owner, uninstall, update_cmd_fleet, update_cmd_posix_pause,
    update_launch_files, update_launchd_guard,
)

posix = pytest.mark.platforms("posix")
LABEL = "ai.hermes.gateway"
OLD, NEW = "<old/>", "<new/>"
OLD_UNIT = "[Service]\nExecStart=/home/u/.hermes/bin/hermes gateway run\nRestartSec=30\n"
NEW_UNIT = OLD_UNIT.replace("RestartSec=30", "RestartSec=5")
ADVICE_FOLDER = "Unlock its folder (`"
ADVICE = {"locked": "Unlock it (`", "read-only": "writable", "read-only-mount": "writable", "disk-full": "Free disk space",
          "launcher-disk-full": "disk is not full"}
UNIT_REASONS = [pytest.param(reason, marks=posix) for reason in ADVICE]
REASONS = [*UNIT_REASONS, pytest.param("uchg", marks=pytest.mark.platforms("macos"))]


@pytest.fixture(autouse=True)
def fresh_process(monkeypatch):
    """What one ``hermes`` process remembers about failed writes."""
    monkeypatch.setattr(update_launch_files, "_outcome", {})
    monkeypatch.setattr(update_launch_files, "_recorded", set())
    monkeypatch.setattr(update_launch_files, "_profiles", {})
    gateway_service_file.not_updated.clear()
    yield
    gateway_service_file.not_updated.clear()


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
    assert len(lines) == 1 and str(path) in lines[0] and "NOT updated and still names the old" in lines[0], out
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


@posix
@pytest.mark.parametrize("chown_fails", [False, True])
def test_the_new_file_keeps_the_owner_of_the_old_one(tmp_path, monkeypatch, chown_fails):
    """root rewrites a user's file (``sudo hermes``): the user must still own it."""
    path = tmp_path / "hermes-gateway.service"
    path.write_text(OLD_UNIT, encoding="utf-8")
    owner, given = path.stat(), []

    def chown(target, uid, gid):
        given.append((Path(target).parent, uid, gid))
        if chown_fails:
            raise PermissionError(errno.EPERM, "Operation not permitted")
    real_fstat = os.fstat

    def fstat(fd):  # a new file belongs to root
        info = list(real_fstat(fd))
        info[stat.ST_UID] += 1
        return os.stat_result(info)
    monkeypatch.setattr(os, "fstat", fstat)
    monkeypatch.setattr(os, "chown", chown)
    gateway_service_file.write_service_file(path, NEW_UNIT.encode())
    assert given == [(tmp_path, owner.st_uid, owner.st_gid)]
    assert path.read_text(encoding="utf-8") == NEW_UNIT


@posix
def test_the_folder_is_synced_after_the_rename(tmp_path, monkeypatch):
    path, steps = tmp_path / "hermes-gateway.service", []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        steps.append("sync folder" if stat.S_ISDIR(os.fstat(fd).st_mode) else "sync file")
        real_fsync(fd)

    def replace(*args):
        steps.append("rename")
        real_replace(*args)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    gateway_service_file.write_service_file(path, NEW_UNIT.encode())
    assert steps == ["sync file", "rename", "sync folder"]


@posix
@pytest.mark.parametrize("name", [f"{LABEL}.plist", "hermes-gateway.service"])
def test_no_two_writes_share_a_temp_name_and_no_service_manager_loads_one(tmp_path, monkeypatch, name):
    """A name left by a killed writer, or in use by another one, must not stop this write."""
    path, temps = tmp_path / name, []
    real_replace = os.replace

    def replace(source, target):
        temps.append(Path(source))
        real_replace(source, target)
        Path(source).write_text("left over", encoding="utf-8")
    monkeypatch.setattr(os, "replace", replace)
    for _ in range(2):
        gateway_service_file.write_service_file(path, NEW_UNIT.encode())
    assert len(set(temps)) == 2 and all(temp.parent == tmp_path for temp in temps)
    assert all(temp.suffix not in (".plist", ".service", ".conf") for temp in temps)


@posix
def test_a_launcher_that_cannot_be_written_names_the_launcher_and_keeps_the_definition(tmp_path):
    path, launcher = tmp_path / "hermes-gateway.service", tmp_path / "bin" / "hermes"
    path.write_text(OLD_UNIT, encoding="utf-8")

    def prepare():
        raise OSError(errno.EROFS, "Read-only file system", str(launcher))
    with pytest.raises(gateway_service_file.ServiceFileWriteError) as failed:
        gateway_service_file.publish_service_definition(path, NEW_UNIT, prepare)
    assert str(launcher) in str(failed.value) and "hermes-gateway.service was NOT updated" in str(failed.value)
    assert path.read_text(encoding="utf-8") == OLD_UNIT


def _lock_folder(monkeypatch, folder, code=errno.EPERM):
    """An immutable folder (or a full disk): its files open for writing, but none can be created."""
    real_open = os.open

    def refuse(target, flags, *args, **kw):
        if flags & os.O_CREAT and Path(target).parent == folder:
            raise OSError(code, os.strerror(code), str(target))
        return real_open(target, flags, *args, **kw)
    monkeypatch.setattr(os, "open", refuse)


@posix
@pytest.mark.parametrize("installed", [True, False])
def test_a_locked_folder_is_named_as_the_thing_to_unlock(tmp_path, monkeypatch, installed):
    path = tmp_path / "hermes-gateway.service"
    if installed:
        path.write_text(OLD_UNIT, encoding="utf-8")
    _lock_folder(monkeypatch, tmp_path)
    with pytest.raises(gateway_service_file.ServiceFileWriteError) as failed:
        gateway_service_file.publish_service_definition(path, NEW_UNIT, lambda: None)
    assert ADVICE_FOLDER in str(failed.value) and f" {tmp_path}`)" in str(failed.value)


@posix
def test_migrates_restore_of_a_legacy_unit_never_leaves_a_half_file(tmp_path, monkeypatch, break_writes):
    from hermes_cli import gateway_migrate_backends_host as host
    monkeypatch.setattr(host, "_systemctl", lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""))
    backup, unit = tmp_path / "backup", tmp_path / "units" / "hermes.service"
    backup.write_text(OLD_UNIT, encoding="utf-8")
    unit.parent.mkdir()
    rec = {"unit": unit.name, "path": str(unit), "backup": str(backup)}
    with monkeypatch.context() as full:
        def fsync(fd):
            raise OSError(errno.ENOSPC, "No space left on device")
        full.setattr(os, "fsync", fsync)
        with pytest.raises(OSError, match="No space left"):
            host.SystemHost(tmp_path).restore_legacy_unit(rec)
    assert list(unit.parent.iterdir()) == []

    host.SystemHost(tmp_path).restore_legacy_unit(rec)
    assert unit.read_text(encoding="utf-8") == OLD_UNIT
    backup.write_text(NEW_UNIT, encoding="utf-8")
    host.SystemHost(tmp_path).restore_legacy_unit(rec)
    assert unit.read_text(encoding="utf-8") == OLD_UNIT, "a unit that is there is the user's: never replaced"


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
    monkeypatch.setattr(update_launchd_guard, "arm", lambda *a: None)  # tests/hermes_cli/test_update_launchd_guard.py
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
    out = capsys.readouterr().out
    _assert_reported(out, launchd.plist, reason)
    assert out.splitlines()[-1].startswith("✓ ") and "on the old service definition" in out.splitlines()[-1]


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


def _refused_uninstall(uninstall, path, capsys):
    before = path.read_bytes()
    with pytest.raises(SystemExit) as exc:
        uninstall()
    assert exc.value.code == 1 and path.read_bytes() == before and _no_leftovers(path)
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1 and f"Could not remove {path} (" in lines[0] and "nothing was stopped" in lines[0]
    return lines[0]


@pytest.mark.parametrize("reason", [pytest.param("locked", marks=posix), pytest.param("read-only-mount", marks=posix),
                                    pytest.param("folder", marks=posix),
                                    pytest.param("uchg", marks=pytest.mark.platforms("macos"))])
def test_a_launchd_uninstall_that_cannot_delete_the_plist_stops_nothing(launchd, break_writes, monkeypatch, capsys, reason):
    if reason == "folder":
        _lock_folder(monkeypatch, launchd.plist.parent)
    else:
        break_writes(launchd.plist, reason)
    line = _refused_uninstall(gw.launchd_uninstall, launchd.plist, capsys)
    assert launchd.calls == [] and launchd.loaded == OLD
    assert (ADVICE_FOLDER if reason == "folder" else ADVICE.get(reason, "Unlock it (`")) in line


@posix
@pytest.mark.parametrize("reason", ["disk-full", "read-only", "link", None])
def test_a_launchd_uninstall_still_removes_what_can_be_deleted(launchd, break_writes, monkeypatch, tmp_path, reason):
    """A full disk and the file's own read-only bit do not stop a delete, nor does a link's target."""
    target = tmp_path / "real.plist"
    if reason == "link":
        launchd.plist.rename(target)
        launchd.plist.symlink_to(target)
        real_open = os.open

        def through_the_link(path, flags, *args, **kw):
            if Path(path) == launchd.plist and flags & os.O_WRONLY and not flags & os.O_NOFOLLOW:
                raise OSError(errno.EPERM, "Operation not permitted", str(path))
            return real_open(path, flags, *args, **kw)
        monkeypatch.setattr(os, "open", through_the_link)
    elif reason == "disk-full":
        _lock_folder(monkeypatch, launchd.plist.parent, errno.ENOSPC)
    elif reason:
        break_writes(launchd.plist, reason)
    gw.launchd_uninstall()
    assert launchd.loaded is None and list(launchd.plist.parent.iterdir()) == []
    assert reason != "link" or target.exists()


def _hermes_uninstall(monkeypatch, system):
    """``hermes uninstall``'s gateway step, with the service files and the remover of *system*."""
    for table in ("_GATEWAY_SERVICE_FILES", "_GATEWAY_SERVICE_REMOVERS"):
        monkeypatch.setattr(uninstall, table, {platform.system(): getattr(uninstall, table)[system]})
    monkeypatch.setattr(gw, "find_gateway_pids", lambda *a, **k: [7])
    killed = []
    monkeypatch.setattr(gw, "kill_gateway_processes", lambda *a, **k: killed.append(7) or 1)
    return killed


@posix
@pytest.mark.parametrize("reason", ["locked", "folder", None])
def test_hermes_uninstall_checks_every_plist_before_it_stops_a_gateway(launchd, break_writes, monkeypatch, capsys, reason):
    other = launchd.plist.with_name(f"{LABEL}-coder.plist")  # sorts first: nothing may happen to it either
    other.write_text(OLD, encoding="utf-8")
    killed = _hermes_uninstall(monkeypatch, "Darwin")
    if reason is None:
        assert uninstall.uninstall_gateway_service() is True
        assert killed and launchd.loaded is None and list(launchd.plist.parent.iterdir()) == []
        return
    if reason == "folder":
        _lock_folder(monkeypatch, launchd.plist.parent)
    else:
        break_writes(launchd.plist, reason)
    with pytest.raises(SystemExit) as exc:
        uninstall.uninstall_gateway_service()
    assert exc.value.code == 1 and not killed and launchd.calls == [] and launchd.loaded == OLD
    assert sorted(launchd.plist.parent.iterdir()) == sorted([launchd.plist, other])
    assert "nothing was stopped or removed" in capsys.readouterr().out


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
    monkeypatch.setattr(update_cmd_fleet, "_systemctl", lambda cmd, **_k: SimpleNamespace(returncode=0, stdout="", stderr=""))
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


@pytest.mark.parametrize("reason", [pytest.param("locked", marks=posix), pytest.param("folder", marks=posix)])
def test_a_systemd_uninstall_that_cannot_delete_the_unit_stops_nothing(systemd, break_writes, monkeypatch, capsys, reason):
    monkeypatch.setattr(gw, "_assert_may_remove_systemd_unit", lambda system: None)
    if reason == "folder":
        _lock_folder(monkeypatch, systemd.unit.parent)
    else:
        break_writes(systemd.unit, reason)
    _refused_uninstall(gw.systemd_uninstall, systemd.unit, capsys)
    assert systemd.calls == []


@posix
@pytest.mark.parametrize("scope, root, refused", [("user", False, True), ("system", True, True), ("system", False, False)])
def test_hermes_uninstall_checks_the_unit_before_it_stops_a_gateway(
        systemd, break_writes, monkeypatch, tmp_path, capsys, scope, root, refused):
    """Without root the system unit is left alone, so its lock stops nothing."""
    monkeypatch.setattr(gw, "get_systemd_unit_path",
                        lambda system=False: systemd.unit if system == (scope == "system") else tmp_path / "none.service")
    monkeypatch.setattr(gw, "_systemd_unit_belongs_to_current_home", lambda system: True)
    monkeypatch.setattr(uninstall.os, "geteuid", lambda: 0 if root else 1000)
    ran = []
    monkeypatch.setattr(uninstall.subprocess, "run", lambda cmd, **k: ran.append(cmd))
    killed = _hermes_uninstall(monkeypatch, "Linux")
    break_writes(systemd.unit, "locked")
    if refused:
        _refused_uninstall(uninstall.uninstall_gateway_service, systemd.unit, capsys)
    else:
        assert uninstall.uninstall_gateway_service() is True
        assert "needs sudo to remove" in capsys.readouterr().out
    assert ran == [] and bool(killed) is not refused and systemd.unit.exists()


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("seen_by", ["ismount", "mountinfo"])
def test_a_unit_that_is_a_mount_point_is_refused_before_the_stop(systemd, monkeypatch, tmp_path, capsys, seen_by):
    """A bind mount from the same filesystem has the folder's device number, so ``os.path.ismount`` says no."""
    monkeypatch.setattr(gw, "_assert_may_remove_systemd_unit", lambda system: None)
    unit = tmp_path / "my units" / systemd.unit.name
    unit.parent.mkdir()
    systemd.unit.rename(unit)
    monkeypatch.setattr(gw, "get_systemd_unit_path", lambda system=False: unit)
    if seen_by == "ismount":
        monkeypatch.setattr(os.path, "ismount", lambda path: Path(path) == unit)
    else:
        real_read, escaped = Path.read_text, str(unit).replace(" ", "\\040")

        def read_text(self, *args, **kw):
            line = f"3019 3013 259:0 /src/a.service {escaped} rw,noatime master:118 - xfs /dev/nvme1n1 rw\n"
            return line if str(self) == "/proc/self/mountinfo" else real_read(self, *args, **kw)
        monkeypatch.setattr(Path, "read_text", read_text)
    line = _refused_uninstall(gw.systemd_uninstall, unit, capsys)
    assert systemd.calls == [] and "it is a mount point" in line and f"`sudo umount '{unit}'`" in line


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
    update_launch_files.settle_not_updated(_restart_phase(restarted=["hermes-gateway"]))
    _unit_untouched(systemd)
    out = capsys.readouterr().out
    assert "Free disk space" in out and out.count("follow-up 'launch_files' did not finish") == 1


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


UNIT = "hermes-gateway"


def _restart_phase(restarted=(), failed=(), errors=(), scoped=(), failed_scoped=()):
    return SimpleNamespace(restarted_services=list(restarted), failed_or_stale_units=list(failed), phase_errors=list(errors),
                           restarted_scoped_units=set(scoped), failed_scoped_units=set(failed_scoped))


@posix
@pytest.mark.parametrize("phase, state, outcome", [
    (_restart_phase([UNIT], [UNIT], scoped=[f"user/{UNIT}"], failed_scoped=[f"system/{UNIT}"]), "active", update_launch_files._DOWN),
    (_restart_phase([UNIT], [UNIT], scoped=[f"system/{UNIT}"], failed_scoped=[f"user/{UNIT}"]), "active", update_launch_files._RUNS),
    (_restart_phase([], [UNIT], failed_scoped=[f"user/{UNIT}"]), "inactive", None),
    (_restart_phase([UNIT], [], scoped=[f"user/{UNIT}"]), "inactive", None),
    (_restart_phase([UNIT], [], scoped=[f"system/{UNIT}"]), "failed", update_launch_files._DOWN),
    (_restart_phase([UNIT], [], scoped=[f"system/{UNIT}"]), "activating", update_launch_files._DOWN),
    (_restart_phase([UNIT], [], scoped=[f"system/{UNIT}"]), "", update_launch_files._DOWN),
    (_restart_phase([UNIT], [], failed_scoped=[f"system/{UNIT}"]), "active", update_launch_files._RUNS),
    (_restart_phase([UNIT], [], scoped=[f"system/{UNIT}"]), "active", update_launch_files._DOWN),
    (_restart_phase([UNIT], [], scoped=[f"system/{UNIT}", f"user/{UNIT}"]), "active", update_launch_files._RUNS),
], ids=["failed-here", "failed-in-the-other", "only-the-other-failed", "only-the-other-restarted", "died-after-restart",
        "restarts-in-a-loop", "systemd-does-not-say-the-fleet-check-does", "fleet-check-proved-it-current",
        "active-but-the-fleet-check-found-its-gateway-down", "active-and-the-down-row-can-be-the-others"])
def test_a_systemd_unit_is_judged_by_its_own_scope_and_its_state_now(
        systemd, break_writes, monkeypatch, capsys, phase, state, outcome):
    """The fleet check's ``down`` row names the profile, which both units share; a gateway that died at startup has none."""
    monkeypatch.setattr(gw, "_SYSTEM_UNIT_DIR", systemd.unit.parent)  # the unit that cannot be written is the system one
    asked = []

    def systemctl(cmd, **_k):
        asked.append("--user" in cmd)
        return SimpleNamespace(returncode=0, stdout=f"LoadState=loaded\nActiveState={state}\n" if state else "", stderr="")
    monkeypatch.setattr(update_cmd_fleet, "_systemctl", systemctl)
    monkeypatch.setattr(update_launch_files, "_definition_profiles", lambda: {systemd.unit: "default"})
    break_writes(systemd.unit, "locked")
    gw.refresh_systemd_unit_if_needed()
    proved = bool(phase.failed_scoped_units) and not phase.failed_or_stale_units
    rows = [] if proved or state in ("failed", "activating") else [{"profile": "default", "pid": 7, "state": "down"}]
    update_launch_files.settle_not_updated(phase, rows)
    assert update_launch_files.report_not_updated() is (outcome == update_launch_files._DOWN) and True not in asked
    last = capsys.readouterr().out.splitlines()[-1]
    assert (outcome or "its service keeps the old definition") in last
    assert "then run `sudo hermes gateway restart --system`." in last


@posix
@pytest.mark.parametrize("down_profile, down", [("coder", True), ("default", False)])
def test_a_gateway_the_fleet_check_found_down_is_not_reported_as_running(
        launchd, break_writes, monkeypatch, tmp_path, capsys, down_profile, down):
    """It started (a fresh pid, so the restart phase counted it) and exited before the check."""
    from hermes_cli import update_receipt
    from hermes_constants import get_hermes_home
    root = get_hermes_home()
    monkeypatch.setattr(update_receipt, "_profile_homes", lambda: [("default", root), ("coder", root / "profiles" / "coder")])
    monkeypatch.setattr(gw, "get_launchd_label",
                        lambda: f"{LABEL}-coder" if get_hermes_home().name == "coder" else LABEL)
    plist = launchd.plist.with_name(f"{LABEL}-coder.plist")
    plist.write_text(OLD, encoding="utf-8")
    break_writes(plist, "locked")
    with pytest.raises(gateway_service_file.ServiceFileWriteError):
        gateway_service_file.publish_service_definition(plist, NEW, lambda: None)
    rows = [{"profile": down_profile, "pid": 7, "state": "down"}]
    monkeypatch.setattr(gw, "_launchctl_supervised_pid", lambda label: 8)  # KeepAlive started it once more
    update_launch_files.settle_not_updated(_restart_phase([plist.stem]), rows)
    assert update_launch_files.report_not_updated() is down
    assert "then run `hermes -p coder gateway restart`." in capsys.readouterr().out.splitlines()[-1]


@posix
def test_an_update_over_a_loaded_job_ends_with_the_definition_it_did_not_update(launchd, break_writes, monkeypatch, capsys):
    """The job is loaded, so the launch-file step leaves its plist to the restart; that write failed, the update printed
    one warning, then "Service restarted", and nothing was recorded (seen on macOS 26.6 with a locked plist)."""
    from hermes_cli import update_receipt
    monkeypatch.setattr(gw, "_locate_launchd_gateway_service", lambda label: ("gui/501", None))
    monkeypatch.setattr(gw, "wait_for_launchd_gateway_supervision", lambda **k: True)
    monkeypatch.setattr("hermes_cli.update_fleet_scope.launchd_label_skip_notice", lambda label: None)
    break_writes(launchd.plist, "locked")
    update_receipt.begin_update_receipt()
    assert gateway_launchd.refresh_unloaded_launchd_plist() is False, "premise: this step skips a loaded job"
    restarted, failed = update_cmd_fleet._restart_launchd_gateway_after_update()
    monkeypatch.setattr(gw, "_launchctl_supervised_pid", lambda label: 8)

    update_launch_files.settle_not_updated(_restart_phase(restarted, failed))
    receipt = json.loads(update_receipt.finalize_update_receipt("success", fleet=[]).read_text(encoding="utf-8"))
    assert update_launch_files.report_not_updated() is False

    _launchd_untouched(launchd)
    assert [f["step"] for f in receipt["followups"]] == ["launch_files"] and receipt["outcome"] == "success"
    out = capsys.readouterr().out
    assert "✓ Service restarted on the old service definition" in out
    last = out.splitlines()[-1]
    assert f"{launchd.plist} was NOT updated (Operation not permitted)" in last and "Unlock it (`" in last
    assert "runs on the old definition, so this does not fail the update" in last


@posix
def test_a_launchd_gateway_that_started_and_died_is_not_reported_as_running(launchd, break_writes, monkeypatch, capsys):
    """The restart phase saw a fresh pid; the gateway then exited and left no row in the fleet check."""
    monkeypatch.setattr(update_launch_files, "_definition_profiles", lambda: {launchd.plist: "default"})
    break_writes(launchd.plist, "locked")
    assert gw.refresh_launchd_plist_if_needed() is None
    update_launch_files.settle_not_updated(_restart_phase([LABEL]), [])
    assert update_launch_files.report_not_updated() is True
    assert "not confirmed running on the old definition" in capsys.readouterr().out.splitlines()[-1]


@posix
def test_an_update_whose_launchd_fallback_does_not_start_exits_1(launchd, break_writes, monkeypatch, tmp_path, capsys):
    """``launchd_restart`` ends with exit 1 there. That skipped the settlement, and the update exited 0."""
    from hermes_cli import update_completion, update_receipt
    fake_run = subprocess.run

    def run(cmd, *args, check=False, **kw):
        if cmd[1] == "kickstart":
            raise subprocess.CalledProcessError(5, cmd)
        return fake_run(cmd, *args, check=check, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(gw, "_spawn_detached_gateway", lambda: False)
    monkeypatch.setattr("hermes_cli.update_fleet_scope.launchd_label_skip_notice", lambda label: None)
    break_writes(launchd.plist, "locked")
    update_receipt.begin_update_receipt()
    started = update_receipt._current.get()
    update_receipt._current.reset(started.current_token)

    def selected(_request):
        restarted, failed = update_cmd_fleet._restart_launchd_gateway_after_update()
        assert (restarted, failed) == ([], [LABEL])
        update_launch_files.settle_not_updated(_restart_phase(restarted, failed))
        update_receipt.finalize_update_receipt("success", fleet=[])
        return True
    monkeypatch.setattr(update_completion, "_complete_selected", selected)
    request = {"receipt": started.data, "windows_resume": None, "gateway_mode": False, "desktop": False}
    assert update_completion._finish(request, tmp_path / "result.json") == 1
    receipt = json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))["receipt"]
    assert receipt["outcome"] == "partial" and receipt["user_action"]
    assert [f["step"] for f in receipt["followups"]] == ["launch_files"]
    assert "exits 1" in capsys.readouterr().out.splitlines()[-1]


@posix
@pytest.mark.parametrize("phase, down", [
    (_restart_phase(restarted=["hermes-gateway"]), False),
    (_restart_phase(restarted=["hermes-gateway.service"], errors=["another gateway"]), False),
    (_restart_phase(), False),  # it was not running, or its restart is pending: nothing went down
    (_restart_phase(failed=["hermes-gateway"]), True),
    (_restart_phase(errors=["hermes-gateway did not start"]), True),
], ids=["restarted", "restarted-other-failed", "left-alone", "failed", "phase-error"])
def test_the_update_exits_1_only_when_the_old_definition_may_be_down(systemd, break_writes, capsys, phase, down):
    from hermes_cli import update_completion, update_receipt
    break_writes(systemd.unit, "locked")
    update_receipt.begin_update_receipt()
    run = update_receipt._current.get()
    update_receipt._current.reset(run.current_token)  # the parent's receipt; the completion process resumes its data
    request = {"receipt": run.data, "windows_resume": None, "gateway_mode": False, "desktop": False}

    def selected(_request):
        gw.refresh_systemd_unit_if_needed()
        update_launch_files.settle_not_updated(phase)
        update_receipt.finalize_update_receipt("success", fleet=[])
        return True
    result = systemd.unit.parent.parent / "result.json"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(update_completion, "_complete_selected", selected)
        assert update_completion._finish(request, result) == int(down)
    response = json.loads(result.read_text(encoding="utf-8"))
    assert response["exit_code"] == int(down)
    assert response["receipt"]["outcome"] == ("partial" if down else "success")
    assert bool(response["receipt"].get("user_action")) is down
    last = capsys.readouterr().out.splitlines()[-1]
    assert "was NOT updated" in last and ("exits 1" if down else "does not fail the update") in last


def test_an_update_that_wrote_every_definition_adds_no_line(capsys):
    update_launch_files.settle_not_updated(_restart_phase(failed=["hermes-gateway"]))
    assert update_launch_files.report_not_updated() is False and capsys.readouterr().out == ""


@posix
def test_a_definition_written_after_all_is_no_longer_reported(systemd, monkeypatch, break_writes, capsys):
    with monkeypatch.context() as full:
        def fsync(fd):
            raise OSError(errno.ENOSPC, "No space left on device")
        full.setattr(os, "fsync", fsync)
        assert gw.refresh_systemd_unit_if_needed() is None
    assert gw.refresh_systemd_unit_if_needed() is True
    capsys.readouterr()
    assert update_launch_files.report_not_updated() is False and capsys.readouterr().out == ""
