"""t_af354475: a kanban run's recorded memory is the peak of EVERYTHING it started, not of the login session that
happened to be open when its lease was released.

ACE-MEDIA 2026-12-21, run 123649: its commands ran in session scopes 110063 (38.1 GB), 110165 (41.8 GB) and 110198
(38.1 GB), each ended with the ssh master that opened it; the release read a fourth, empty one and the allocator
recorded 0.007 GB. ``PoolHost`` below is that host: the reader's REAL shell runs against a fake cgroup tree, register
and journal, so the pre-fix reader fails here with the incident's own number.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_headroom as kh
from hermes_cli import kanban_worker_pool as kwp
from tools.environments import ssh as ssh_env

pytestmark = pytest.mark.platforms("linux")   # logind session scopes, stat -c

BOOT = "f7661f98-0436-4d77-9e00-6acd445d3aaa"
FP = {"host": "ace-media", "target": "ace@ace-media", "port": 22, "run_id": 7}
GIB = 2 ** 30
FRESH = "session-110968.scope"     # the session the release itself lands in

JOURNALCTL = r"""#!/bin/sh
# one file per ended unit: <boot without dashes>.<unit>.<message id>.<field>
for a in "$@"; do case "$a" in
  _BOOT_ID=*) b=${a#*=};; UNIT=*) u=${a#*=};; MESSAGE_ID=*) m=${a#*=};; --output-fields=*) f=${a#*=};;
esac; done
cat "$JOURNAL/$b.$u.$m.$f" 2>/dev/null
"""
RESOURCES, DEACTIVATED = "ae8f7b866b0347b9af31fe1c80b127c0", "7ad2d189f7e94e70a38c781354912448"


class PoolHost:
    def __init__(self, tmp: Path):
        self.tmp, self.calls, self.master = tmp, [], True
        self.scopes = tmp / "cg" / "user.slice" / f"user-{os.getuid()}.slice"
        self.register = tmp / "home" / ".hermes-run" / "scopes" / "run7"
        for d in (self.scopes, self.register, tmp / "journal", tmp / "bin"):
            d.mkdir(parents=True)
        (tmp / "boot").write_text(BOOT + "\n")
        for name, body in {"journalctl": JOURNALCTL, "nvidia-smi": "#!/bin/sh\nexit 9\n",
                           "systemctl": "#!/bin/sh\necho 'systemd 259 (259.5-0ubuntu3)'\n"}.items():
            (tmp / "bin" / name).write_text(body)
            (tmp / "bin" / name).chmod(0o755)
        self.live(FRESH, int(0.007 * GIB), 1_000_000, register=False)
        self.enter(FRESH)

    def enter(self, unit):
        (self.tmp / "self").write_text(f"0::/user.slice/user-{os.getuid()}.slice/{unit}\n")

    def note(self, unit, age_s=600, boot=BOOT):
        f = self.register / f"{boot}_{unit}"
        f.touch()
        t = f.stat().st_mtime - age_s
        os.utime(f, (t, t))

    def live(self, unit, peak, usec, register=True):
        d = self.scopes / unit
        d.mkdir()
        (d / "memory.peak").write_text(f"{peak}\n")
        (d / "cpu.stat").write_text(f"usage_usec {usec}\nuser_usec 1\n")
        (d / "cgroup.procs").write_text(f"{os.getpid()}\n")
        if register:
            self.note(unit)

    def ended(self, unit, peak=None, nsec=None, *, deactivated=True, **kw):
        for mid, field, v in ((RESOURCES, "MEMORY_PEAK", peak), (RESOURCES, "CPU_USAGE_NSEC", nsec),
                              (DEACTIVATED, "UNIT", unit if deactivated else None)):
            if v is not None:
                (self.tmp / "journal" / f"{BOOT.replace('-', '')}.{unit}.{mid}.{field}").write_text(f"{v}\n")
        self.note(unit, **kw)

    def sh(self, script):
        for real, fake in (("/sys/fs/cgroup", "cg"), ("/proc/self/cgroup", "self"),
                           ("/proc/sys/kernel/random/boot_id", "boot")):
            script = script.replace(real, str(self.tmp / fake))
        env = {"HOME": str(self.tmp / "home"), "JOURNAL": str(self.tmp / "journal"),
               "PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}"}
        return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, encoding="utf-8")

    def ssh(self, argv, **kw):
        self.calls.append(argv)
        if "-O" in argv:
            return SimpleNamespace(returncode=0 if self.master else 255, stdout="", stderr="")
        return self.sh(argv[-1])


@pytest.fixture
def host(tmp_path, monkeypatch):
    import tempfile
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    sock = ssh_env.control_socket_path("ace", "ace-media", 22, "run7")
    sock.parent.mkdir(parents=True)
    sock.touch()
    h = PoolHost(tmp_path)
    h.sock = sock
    return h


def measure(host):
    return kh.measure_run_footprint(FP, runner=host.ssh)


def test_the_incident_run_is_recorded_at_its_real_peak(host):
    host.ended("session-110063.scope", 40909529088, 123_234_000_000, age_s=6260)
    host.ended("session-110165.scope", 44882407424, 219_053_000_000, age_s=5376)
    host.ended("session-110198.scope", 40909529088, 2_284_278_000_000, age_s=5107)
    got = measure(host)
    assert got["ram_gb"] == round(44882407424 / GIB, 3) == 41.8    # pre-fix: 0.007
    assert got["cpu_s"] == pytest.approx(2626.565)
    assert got["wall_s"] == pytest.approx(6260, abs=5) and got["cpus"] == pytest.approx(0.42, abs=0.01)


def test_live_sibling_scopes_add_and_an_ended_one_does_not(host):
    host.live("session-1.scope", 1 * GIB, 1_000_000)
    host.live("session-2.scope", 2 * GIB, 199_000_000)
    host.ended("session-3.scope", 2 * GIB, 4_000_000_000)
    got = measure(host)
    assert got["ram_gb"] == 3.0 and got["cpu_s"] == 204.0
    assert "gpu_mib" not in got                                    # nvidia-smi failed: unmeasured, never 0


def test_an_ended_scope_systemd_logged_nothing_for_is_charged_the_log_threshold(host):
    host.ended("session-4.scope")
    assert measure(host)["ram_gb"] == round(kh._UNLOGGED_PEAK_BYTES / GIB, 3)


@pytest.mark.parametrize("lost", [
    dict(peak=None, nsec=9_000_000_000),            # systemd < 256 journals CPU only
    dict(deactivated=False),                        # no record at all (rotated journal, no read access)
])
def test_one_unreadable_scope_makes_the_run_unmeasured(host, lost):
    host.live("session-1.scope", 1 * GIB, 1_000_000)
    host.ended("session-5.scope", **lost)
    with pytest.raises(RuntimeError, match="no recorded peak for session-5.scope"):
        measure(host)


def test_old_systemd_silence_is_not_read_as_a_small_scope(host):
    (host.tmp / "bin" / "systemctl").write_text("#!/bin/sh\necho 'systemd 255 (255.4-1ubuntu8.18)'\n")
    host.ended("session-6.scope")
    with pytest.raises(RuntimeError, match="no recorded peak"):
        measure(host)


def test_a_scope_of_another_boot_never_reads_this_boots_namesake(host):
    host.live("session-1.scope", 1 * GIB, 1_000_000, register=False)
    host.note("session-1.scope", boot="00000000-0000-4000-8000-000000000000")
    with pytest.raises(RuntimeError, match="no recorded peak"):
        measure(host)


def test_a_run_with_no_register_is_unmeasured(host):
    host.register.rmdir()
    with pytest.raises(RuntimeError, match="no scope register"):
        measure(host)


def test_a_finished_worker_is_read_over_a_fresh_worker_login(host, monkeypatch):
    host.ended("session-110165.scope", 44882407424, 219_053_000_000)
    host.master = False
    row = SimpleNamespace(name="ace-media", target="ace@ace-media", ssh_port=22, ssh_identity=None)
    monkeypatch.setattr(kwp, "read_pool", lambda *a, **k: SimpleNamespace(pool_hosts=(row,)))
    assert measure(host)["ram_gb"] == 41.8
    assert "-S" not in host.calls[-1] and host.calls[-1][-2] == "ace@ace-media"
    monkeypatch.setattr(kwp, "read_pool", lambda *a, **k: SimpleNamespace(pool_hosts=()))
    with pytest.raises(RuntimeError, match="no live ssh master"):
        measure(host)


def test_every_command_registers_the_scope_it_runs_in_once(host):
    reg = ssh_env._register_scope("run7")
    for unit in ("session-11.scope", "session-11.scope", "session-12.scope"):
        host.enter(unit)
        res = host.sh("set -u\n" + reg + 'echo "[${_vr_c-}${_vr_b-}${_vr_d-}${_vr_f-}]"')
        assert (res.stdout, res.stderr, res.returncode) == ("[]\n", "", 0)
    assert sorted(p.name for p in host.register.iterdir()) == [f"{BOOT}_session-11.scope", f"{BOOT}_session-12.scope"]


def test_no_session_scope_registers_nothing_and_says_nothing(host):
    (host.tmp / "self").unlink()                                  # macOS: no /proc
    res = host.sh(ssh_env._register_scope("run7") + "echo ok")
    assert (res.stdout, res.stderr) == ("ok\n", "")
    host.enter("../../init.scope")
    host.sh(ssh_env._register_scope("run7"))
    assert list(host.register.iterdir()) == []
    assert ssh_env._register_scope("") == ssh_env._register_scope("a/../b") == ""


def test_a_run_scoped_environment_registers_and_an_unscoped_one_does_not(monkeypatch):
    sent = []
    monkeypatch.setattr(ssh_env, "_popen_bash", lambda cmd, *a, **k: sent.append(cmd[-1]) or SimpleNamespace())
    monkeypatch.setattr(ssh_env, "_ensure_ssh_available", lambda: None)
    monkeypatch.setattr(ssh_env.SSHEnvironment, "_establish_connection", lambda self: None)
    monkeypatch.setattr(ssh_env.SSHEnvironment, "_detect_remote_home", lambda self: "/home/ace")
    monkeypatch.setattr(ssh_env.SSHEnvironment, "init_session", lambda self: None)
    for scope in ("run7", ""):
        ssh_env.SSHEnvironment("ace-media", "ace", sync_files=False, control_scope=scope)._run_bash("true")
    assert "scopes/run7" in sent[0] and "/scopes/" not in sent[1]
