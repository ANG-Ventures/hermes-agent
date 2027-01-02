"""t_af354475: a kanban run's recorded memory is the peak of EVERYTHING it started, not of the login session that
happened to be open when its lease was released.

ACE-MEDIA 2026-12-21, run 123649: its commands ran in session scopes 110063 (38.1 GB), 110165 (41.8 GB) and 110198
(38.1 GB), each ended with the ssh master that opened it; the release read a fourth, empty one and the allocator
recorded 0.007 GB. ``PoolHost`` below is that host: the reader's REAL shell runs against a fake cgroup tree, register
and journal, so the pre-fix reader fails here with the incident's own number.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_headroom as kh
from hermes_cli import kanban_worker_pool as kwp
from terminal_backends import ssh as ssh_env

pytestmark = pytest.mark.platforms("linux")   # logind session scopes, stat -c

BOOT = "f7661f98-0436-4d77-9e00-6acd445d3aaa"
FP = {"host": "ace-media", "target": "ace@ace-media", "port": 22, "run_id": 7}
GIB = 2 ** 30
FRESH = "session-110968.scope"     # the session the release itself lands in

# journalctl's own match rule: values of one field are alternatives, different fields must all match
JOURNALCTL = """#!%s
import collections, json, os, sys
want = collections.defaultdict(set)
for a in sys.argv[1:]:
    if not a.startswith("-") and "=" in a:
        want[a.split("=", 1)[0]].add(a.split("=", 1)[1])
for line in open(os.environ["JOURNAL"]):
    rec = json.loads(line)
    if all(rec.get(k) in v for k, v in want.items()):
        print(line, end="")
""" % sys.executable


class PoolHost:
    def __init__(self, tmp: Path):
        self.tmp, self.calls, self.master = tmp, [], True
        self.login_shell = "bash"
        self.scopes = tmp / "cg" / "user.slice" / f"user-{os.getuid()}.slice"
        self.register = tmp / "home" / ".hermes-run" / "scopes" / "run7"
        for d in (self.scopes, self.register, tmp / "bin"):
            d.mkdir(parents=True)
        self.manager = f"/user.slice/user-{os.getuid()}.slice"
        self.fleetwork = f"{self.manager}/user@{os.getuid()}.service/fleetwork.slice"
        (tmp / "journal").write_text("")
        (tmp / "boot").write_text(BOOT + "\n")
        for name, body in {"journalctl": JOURNALCTL, "nvidia-smi": "#!/bin/sh\nexit 9\n",
                           "systemctl": "#!/bin/sh\necho 'systemd 259 (259.5-0ubuntu3)'\n"}.items():
            (tmp / "bin" / name).write_text(body)
            (tmp / "bin" / name).chmod(0o755)
        self.live(FRESH, int(0.007 * GIB), 1_000_000, register=False)
        self.enter(FRESH)

    def path(self, unit):
        return f"{self.fleetwork if unit.startswith('fleetwork-') else self.manager}/{unit}"

    def enter(self, unit):
        (self.tmp / "self").write_text(f"0::{self.path(unit)}\n")

    def note(self, unit, age_s=600, boot=BOOT):
        f = self.register / f"{boot}_{unit}"
        f.write_text(self.path(unit) + "\n")
        t = f.stat().st_mtime - age_s
        os.utime(f, (t, t))

    def live(self, unit, peak, usec, register=True):
        d = self.tmp / "cg" / self.path(unit)[1:]
        d.mkdir(parents=True)
        (d / "memory.peak").write_text(f"{peak}\n")
        (d / "cpu.stat").write_text(f"usage_usec {usec}\nuser_usec 1\n")
        (d / "cgroup.procs").write_text(f"{os.getpid()}\n")
        if register:
            self.note(unit)

    def ended(self, unit, peak=None, nsec=None, *, known=True, **kw):
        """What systemd 259 journals for a scope that stopped: its use, if worth a mention, from the manager that ran
        it; and that it was there (system manager: "deactivated"; user manager: only "started")."""
        user = unit.startswith("fleetwork-")
        base = {"_BOOT_ID": BOOT.replace("-", ""), "_COMM": "systemd", "USER_UNIT" if user else "UNIT": unit,
                "_PID": "13333" if user else "1", "_UID": str(os.getuid()) if user else "0"}
        use = {k: str(v) for k, v in (("MEMORY_PEAK", peak), ("CPU_USAGE_NSEC", nsec)) if v is not None}
        with open(self.tmp / "journal", "a") as f:
            if use:
                f.write(json.dumps({**base, "MESSAGE_ID": kh._MSG_RESOURCES, **use}) + "\n")
            if known:
                f.write(json.dumps({**base, "MESSAGE_ID": kh._MSG_STARTED if user else kh._MSG_DEACTIVATED}) + "\n")
        self.note(unit, **kw)

    def sampled(self, unit, *lines, boot=BOOT):
        """What the scope's memory sampler left beside its register entry."""
        (self.register / f"{boot}_{unit}.mem").write_text("".join(f"{x}\n" for x in lines))

    def usage(self, unit, peak, procs=(), **stat):
        """The scope's memory now; memory.stat holds more keys than these on a real host."""
        d = self.tmp / "cg" / self.path(unit)[1:]
        d.mkdir(parents=True, exist_ok=True)
        keys = dict.fromkeys(("anon", "file", "kernel", "shmem", "inactive_anon", "active_anon", "inactive_file",
                              "active_file", "slab_reclaimable", "slab_unreclaimable", "slab"), 0)
        (d / "cgroup.procs").write_text("".join(f"{p}\n" for p in procs))
        (d / "memory.stat").write_text("".join(f"{k} {v}\n" for k, v in {**keys, **stat}.items()))
        (d / "memory.peak").write_text(f"{peak}\n")

    def registered(self, register=None):
        return sorted(p for p in (register or self.register).iterdir() if p.suffix == ".scope")

    def sh(self, script):
        for real, fake in (("/sys/fs/cgroup", "cg"), ("/proc/self/cgroup", "self"),
                           ("/proc/sys/kernel/random/boot_id", "boot")):
            script = script.replace(real, str(self.tmp / fake))
        env = {"HOME": str(self.tmp / "home"), "JOURNAL": str(self.tmp / "journal"),
               "PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}"}
        return subprocess.run([self.login_shell, "-c", script], env=env, cwd=self.tmp, capture_output=True, text=True, encoding="utf-8")

    def ssh(self, argv, **kw):
        self.calls.append(argv)
        if "-O" in argv:
            return SimpleNamespace(returncode=0 if self.master else 255, stdout="", stderr="")
        return self.sh(argv[-1])


@pytest.fixture
def host(tmp_path, monkeypatch):
    # the shared control dir prefers $XDG_RUNTIME_DIR, which every test on the host would share
    monkeypatch.setattr(ssh_env, "_open_control_dir", lambda: (tmp_path / "tmp" / "hermes-ssh", False))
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


def test_reclaimable_cache_is_not_recorded_as_memory_the_run_needed(host):
    """t_51264630: a worker session on a CI host peaked at 17.47 GiB, 14.96 of it page cache."""
    host.ended("session-1.scope", int(17.47 * GIB), 9_000_000_000)
    host.sampled("session-1.scope", "s", 5_000_000, 2 * GIB, f"e {int(17.47 * GIB)}")
    got = measure(host)
    assert (got["ram_gb"], got["ram_peak_gb"]) == (2.0, 17.47)
    host.live("session-2.scope", 9 * GIB, 1_000_000)
    host.sampled("session-2.scope", "s", 1 * GIB, "e 1", "s", 3 * GIB, f"e {9 * GIB}")
    host.live("session-3.scope", 8 * GIB, 1_000_000)
    host.sampled("session-3.scope", "s", 1 * GIB, f"e {8 * GIB}")
    got = measure(host)
    assert (got["ram_gb"], got["ram_peak_gb"]) == (4.0, 17.47)     # live siblings add, in both


def test_the_incident_run_keeps_its_peak_when_it_was_process_memory(host):
    host.ended("session-110165.scope", 44882407424, 219_053_000_000)
    host.sampled("session-110165.scope", "s", 5_000_000, 44881000000, "e 44882407424")
    assert measure(host)["ram_gb"] == pytest.approx(41.8, abs=0.01)


@pytest.mark.parametrize("lines", [("s", GIB), ("s",), (), ("s", GIB, "s", 2 * GIB, "e 5")])
def test_a_scope_whose_sampler_was_killed_is_charged_its_whole_peak(host, lines):
    host.ended("session-1.scope", 17 * GIB, 9_000_000_000)
    host.sampled("session-1.scope", *lines)
    assert measure(host)["ram_gb"] == 17.0


def test_a_sampler_still_running_at_release_counts_and_a_dead_one_does_not(host):
    host.live("session-1.scope", 17 * GIB, 1_000_000)
    host.sampled("session-1.scope", "s", 2 * GIB)
    assert measure(host)["ram_gb"] == 17.0
    mem = host.register / f"{BOOT}_session-1.scope.mem"
    with subprocess.Popen(["flock", "-nF", str(mem), "cat"], stdin=subprocess.PIPE) as sampler:
        while subprocess.run(["flock", "-n", str(mem), "true"]).returncode == 0:
            time.sleep(0.01)
        assert measure(host)["ram_gb"] == 2.0
        sampler.stdin.close()


def sampler_file(host, unit, until, run="run7"):
    """The sampler's file once ``until(lines)`` holds; it looks once a second."""
    f = host.register.with_name(run) / f"{BOOT}_{unit}.mem"
    end = time.monotonic() + 20
    while time.monotonic() < end:
        lines = f.read_text().split("\n")[:-1] if f.exists() else []
        if until(lines):
            return lines
        time.sleep(0.02)
    raise AssertionError(f"sampler file: {lines}")


def test_a_command_starts_one_sampler_that_keeps_the_non_reclaimable_peak(host):
    unit, reg = "session-11.scope", ssh_env._register_scope("run7")
    cache = dict(active_file=2 * GIB, inactive_file=3 * GIB, slab_reclaimable=GIB)
    host.enter(unit)
    host.usage(unit, 7 * GIB, [os.getpid()], anon=GIB // 2, shmem=GIB // 4, kernel=GIB + GIB // 4, file=5 * GIB, **cache)
    host.sh(reg)
    sampler_file(host, unit, lambda x: x == ["s", str(GIB)])          # anon + shmem + kernel - slab_reclaimable
    host.sh(reg)                                                      # a second command finds one running
    host.usage(unit, 9 * GIB, [os.getpid()], anon=3 * GIB)
    sampler_file(host, unit, lambda x: x[-1] == str(3 * GIB))
    host.usage(unit, 9 * GIB, [os.getpid()], anon=GIB)                # freed: the maximum stays
    time.sleep(1.2)
    host.usage(unit, 9 * GIB, [], anon=0)                             # the last process ended
    lines = sampler_file(host, unit, lambda x: x[-1].startswith("e"))
    assert lines == ["s", str(GIB), str(3 * GIB), f"e {9 * GIB}"]


def test_a_split_scope_is_registered_and_sampled_as_one(host):
    """t_541afab7: a loop's connection is split into <scope>/loop and <scope>/cmds; the run's memory is the scope's."""
    unit = "session-12.scope"
    host.usage(unit, 2 * GIB, [], anon=2 * GIB)
    for part, procs in (("loop", ""), ("cmds", f"{os.getpid()}\n")):
        d = host.tmp / "cg" / host.path(unit)[1:] / part
        d.mkdir()
        (d / "cgroup.procs").write_text(procs)
    (host.tmp / "self").write_text(f"0::{host.path(unit)}/loop\n")
    host.sh(ssh_env._register_scope("run7"))
    assert (host.register / f"{BOOT}_{unit}").read_text() == host.path(unit) + "\n"
    sampler_file(host, unit, lambda x: x == ["s", str(2 * GIB)])
    host.usage(unit, 3 * GIB, [], anon=3 * GIB)
    sampler_file(host, unit, lambda x: x == ["s", str(2 * GIB), str(3 * GIB)])    # a command still runs, so it still looks
    (host.tmp / "cg" / host.path(unit)[1:] / "cmds/cgroup.procs").write_text("")
    sampler_file(host, unit, lambda x: x[-1].startswith("e"))


def test_gpu_memory_of_a_split_scope_counts_both_parts(host):
    """t_541afab7: a command's pid is in <scope>/cmds; the scope's own cgroup.procs is empty."""
    unit = "session-12.scope"
    host.live(unit, 2 * GIB, 1_000_000)
    d = host.tmp / "cg" / host.path(unit)[1:]
    (d / "cgroup.procs").write_text("")
    for part, pid in (("loop", 40), ("cmds", 41)):
        (d / part).mkdir()
        (d / part / "cgroup.procs").write_text(f"{pid}\n")
    (host.tmp / "bin" / "nvidia-smi").write_text("#!/bin/sh\nprintf '41, 6000\\n99, 500\\n'\n")
    assert measure(host)["gpu_mib"] == 6000.0


def test_samplers_that_share_a_scope_do_not_keep_each_other_up(host):
    """t_5de799a4, a pool host 2026-12-25: 22 samplers of different runs in one login session, each taking the others
    for work, none ever ending. Any other process still keeps them all, even a bash that looks almost like one."""
    unit, runs = "session-11.scope", ("run7", "run8")
    procs = host.tmp / "cg" / host.path(unit)[1:] / "cgroup.procs"

    def hold(*pids):    # in one step: a sampler must never read a half-written list
        tmp = procs.with_name("procs.new")
        tmp.write_text("".join(f"{p}\n" for p in pids))
        tmp.replace(procs)

    host.enter(unit)
    with subprocess.Popen(["bash", "-c", "read -rt 60 <> <(:)", "hermes-mem", "/a", "/b"]) as work:
        host.usage(unit, GIB, [work.pid], anon=GIB)
        try:
            for run in runs:
                host.sh(ssh_env._register_scope(run))
                sampler_file(host, unit, lambda x: x == ["s", str(GIB)], run)
            samplers = subprocess.run(["pgrep", "-f", f"hermes-mem .*{host.register.parent}"],
                                      capture_output=True, text=True).stdout.split()
            assert len(samplers) == 2
            hold(work.pid, *samplers)
            time.sleep(2.5)                                           # two looks
            for run in runs:
                assert sampler_file(host, unit, lambda x: True, run) == ["s", str(GIB)]
            hold(*samplers)                                           # the work ended: only samplers are left
            for run in runs:
                assert sampler_file(host, unit, lambda x: x[-1].startswith("e"), run) == ["s", str(GIB), f"e {GIB}"]
        finally:
            hold()
            work.kill()


def test_a_spike_between_two_looks_is_read_from_the_growth_of_the_peak(host):
    unit, reg = "session-11.scope", ssh_env._register_scope("run7")
    host.enter(unit)
    master = host.tmp / "bin" / "sshd-session"                        # the ssh master holds a login session open
    master.symlink_to(shutil.which("sleep"))
    with subprocess.Popen([str(master), "60"]) as sshd:
        host.usage(unit, 6 * GIB, [sshd.pid], anon=GIB, inactive_file=5 * GIB)
        host.sh(reg)
        sampler_file(host, unit, lambda x: x[-1:] == [f"e {6 * GIB}"])
        sshd.kill()
    host.usage(unit, 9 * GIB, [], anon=0, inactive_file=5 * GIB)      # 4 GiB came and went under 5 GiB of cache
    host.sh(reg)
    lines = sampler_file(host, unit, lambda x: x[-1] == f"e {9 * GIB}")
    assert lines[3:] == ["s", str(4 * GIB), f"e {9 * GIB}"]
    host.sh(reg)                                                      # nothing grew: nothing new is charged
    assert sampler_file(host, unit, lambda x: x.count(f"e {9 * GIB}") == 2)[6:] == ["s", f"e {9 * GIB}"]


def test_the_samplers_argv_never_holds_the_commands_text(host):
    """A later ``pgrep -f <job>`` must not find a sampler that an earlier command started."""
    unit = "session-11.scope"
    host.enter(unit)
    host.usage(unit, GIB, [os.getpid()], anon=GIB)
    host.sh(ssh_env._register_scope("run7") + ": my-long-job-t51264630")
    sampler_file(host, unit, lambda x: len(x) == 2)
    found = [subprocess.run(["pgrep", "-f", x], capture_output=True, text=True).stdout.split()
             for x in (f"hermes-mem .*{host.register}", "my-long-job-t51264630")]
    assert found[0] and not found[1]
    host.usage(unit, GIB, [])
    sampler_file(host, unit, lambda x: x[-1].startswith("e"))


def test_live_sibling_scopes_add_and_an_ended_one_does_not(host):
    host.live("session-1.scope", 1 * GIB, 1_000_000)
    host.live("session-2.scope", 2 * GIB, 199_000_000)
    host.ended("session-3.scope", 2 * GIB, 4_000_000_000)
    got = measure(host)
    assert got["ram_gb"] == 3.0 and got["cpu_s"] == 204.0
    assert "gpu_mib" not in got                                    # nvidia-smi failed: unmeasured, never 0


@pytest.mark.parametrize("unit", ["session-4.scope", "fleetwork-41-ab.scope"])
def test_an_ended_scope_systemd_logged_nothing_for_is_charged_the_log_threshold(host, unit):
    host.ended(unit)
    assert measure(host)["ram_gb"] == round(kh._UNLOGGED_PEAK_BYTES / GIB, 3)


def test_a_fleetwork_scope_is_read_live_and_ended(host):
    """t_85df3241: on hosts with systemd-oomd the worker shell runs each command in a scope of its own under
    user@<uid>.service/fleetwork.slice, and the user manager journals it."""
    host.live("session-1.scope", 1 * GIB, 1_000_000)
    host.live("fleetwork-40-aa.scope", 2 * GIB, 1_000_000)
    assert measure(host)["ram_gb"] == 3.0
    host.ended("fleetwork-41-ab.scope", 44882407424, 9_000_000_000)
    got = measure(host)
    assert got["ram_gb"] == 41.8 and got["cpu_s"] == 11.0


def test_a_run_of_many_commands_is_read_in_one_journal_pass(host):
    for i in range(300):
        host.ended(f"fleetwork-{i}-ab.scope", (i + 1) * 2 ** 20 * 100, 2_000_000_000)
    count = host.tmp / "calls"
    real = host.tmp / "bin" / "journalctl"
    real.rename(real.with_name("journalctl.real"))
    real.write_text(f'#!/bin/sh\necho x >> {count}\nexec {real}.real "$@"\n')
    real.chmod(0o755)
    assert measure(host)["ram_gb"] == round(300 * 100 / 1024, 3)
    assert count.read_text().count("x") == 1


@pytest.mark.parametrize("lost", [
    dict(peak=None, nsec=9_000_000_000),            # systemd < 256 journals CPU only
    dict(known=False),                        # no record at all (rotated journal, no read access)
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
    assert [p.name for p in host.registered()] == [f"{BOOT}_session-11.scope", f"{BOOT}_session-12.scope"]


def test_the_register_line_is_what_the_worker_shell_reads_a_runs_temp_folder_from():
    """t_7d23e208: hermes-home's scripts/fleet-worker-shell.sh matches this text in every command it is sent."""
    reg = ssh_env._register_scope(ssh_env.run_control_scope(158977, "t_c5b5f1f8"))
    found = re.search(r'_vr_d="\$HOME/\.hermes-run/scopes/run([0-9]{1,12})-t_([0-9a-f]{4,8})', reg)
    assert found and found.groups() == ("158977", "c5b5f1f8")


def test_the_register_names_the_scope_the_command_runs_in(host):
    unit = "fleetwork-4134342-aF0z.scope"
    host.enter(unit)
    host.sh(ssh_env._register_scope("run7"))
    assert (host.register / f"{BOOT}_{unit}").read_text() == f"{host.fleetwork}/{unit}\n"


def test_a_connection_moved_to_a_top_level_worker_slice_is_registered(host):
    """t_8f42c4f5: hermes-home's fleet-worker-shell moves a connection out of user.slice where user.slice is raised."""
    cgroup = "/fleetwork.slice/fleetwork-session-11.scope"
    (host.tmp / "self").write_text(f"0::{cgroup}\n")
    host.sh(ssh_env._register_scope("run7"))
    assert (host.register / f"{BOOT}_fleetwork-session-11.scope").read_text() == cgroup + "\n"


def test_two_boards_runs_of_one_number_do_not_share_a_register(host):
    """Prism 4fa6dfbe3d3f: run ids are per board."""
    host.live("session-8.scope", 4 * GIB, 1_000_000, register=False)
    host.live("session-9.scope", 1 * GIB, 1_000_000, register=False)
    for task, unit in (("t_aaaaaaaa", "session-8.scope"), ("t_bbbbbbbb", "session-9.scope")):
        host.enter(unit)
        host.sh(ssh_env._register_scope(ssh_env.run_control_scope(7, task)))
        os.utime(host.registered(host.register.with_name(f"run7-{task}"))[0], (1, 1))
    host.master = True
    ssh_env.control_socket_path("ace", "ace-media", 22, "run7-t_bbbbbbbb").touch()
    got = kh.measure_run_footprint({**FP, "task_id": "t_bbbbbbbb"}, runner=host.ssh)
    assert got["ram_gb"] == 1.0


@pytest.mark.parametrize("task", ["t_a; touch pwned", "$(touch pwned)", "../../../old"])
def test_a_card_id_is_never_shell_code_or_a_path_on_the_host(host, task):
    """Prism b37a4d9374ae: a board import keeps the ids of its archive, so a card id can be any string."""
    scope = ssh_env.run_control_scope(7, task)
    ssh_env.control_socket_path("ace", "ace-media", 22, scope).touch()
    with pytest.raises(RuntimeError, match="no scope register"):
        kh.measure_run_footprint({**FP, "task_id": task}, runner=host.ssh)
    assert not list(host.tmp.rglob("pwned"))
    host.live("session-8.scope", 4 * GIB, 1_000_000, register=False)
    host.enter("session-8.scope")
    host.sh(ssh_env._register_scope(scope))
    registered, = host.registered(host.register.parent / scope)
    assert registered.parent.parent == host.register.parent and "." not in scope
    os.utime(registered, (1, 1))
    assert kh.measure_run_footprint({**FP, "task_id": task}, runner=host.ssh)["ram_gb"] == 4.0


def test_the_read_does_not_depend_on_the_accounts_login_shell(host):
    """Prism 828fb0d00f11: sshd hands the command to the login shell, which may be dash."""
    host.login_shell = "sh"
    host.live("session-1.scope", 1 * GIB, 1_000_000)
    host.ended("fleetwork-41-ab.scope", 2 * GIB, 1_000_000_000)
    assert measure(host)["ram_gb"] == 2.0


@pytest.mark.parametrize("login_shell", ["bash", "sh"])
@pytest.mark.parametrize("worker", ["loop", "native lane"])
def test_a_worker_that_runs_on_the_host_is_recorded_not_only_its_last_attach(host, monkeypatch, worker, login_shell):
    """t_338ca78b, run 139275 on a pool host: the loop held over 1 GB in the one connection the stub opened, which nobody
    registered. The stub's own ssh for a kanban_attach at the end was, so the run was recorded at 0.01 GB."""
    from hermes_cli.kanban_loop_stub import ssh_argv
    from hermes_cli.kanban_native_worker import host_argv
    host.login_shell = login_shell
    monkeypatch.setenv("KANBAN_WORKER_PLACEMENT", json.dumps({"host": "ace-media", "env": {
        "TERMINAL_SSH_HOST": "ace-media", "TERMINAL_SSH_USER": "ace", "TERMINAL_SSH_CONTROL_SCOPE": "run7"}}))
    argv = (ssh_argv("a" * 40, "t_0a1b2c3d") if worker == "loop" else
            host_argv(["python3", "/Users/x/.hermes/skills-shared/lane/run_lane.py"], "t_0a1b2c3d"))
    host.live("session-1.scope", int(1.1 * GIB), 60_000_000, register=False)
    host.enter("session-1.scope")
    started = host.sh(argv[-1])         # no generation and no lane script on this host: it ends after the register line
    assert started.returncode in (96, 2) and started.stdout == ""
    for f in host.registered():
        os.utime(f, (time.time() - 600,) * 2)
    host.live("session-2.scope", int(0.01 * GIB), 1_000_000, register=False)
    host.enter("session-2.scope")
    host.login_shell = "bash"           # an attach's own command names bash itself
    host.sh(ssh_env._register_scope("run7"))
    attached = host.register / f"{BOOT}_session-2.scope"
    os.utime(attached, (time.time() - 30,) * 2)
    got = measure(host)
    assert got["ram_gb"] == pytest.approx(1.11, abs=0.01) and got["wall_s"] == pytest.approx(600, abs=5)


def test_a_register_that_cannot_be_written_never_stops_the_command(host):
    (host.register.parent / "run8").write_text("")                # a file where the register directory goes
    res = host.sh("set -e\n" + ssh_env._register_scope("run8") + "echo ok")
    assert (res.stdout, res.stderr, res.returncode) == ("ok\n", "", 0)


def test_no_session_scope_registers_nothing_and_says_nothing(host):
    (host.tmp / "self").unlink()                                  # macOS: no /proc
    res = host.sh("set -e\n" + ssh_env._register_scope("run7") + "echo ok")
    assert (res.stdout, res.stderr) == ("ok\n", "")
    (host.tmp / "self").write_text("0::/init.scope\n")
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
