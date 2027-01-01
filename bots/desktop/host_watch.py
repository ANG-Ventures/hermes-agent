"""Stops a Bot Desktop on an ssh host once nobody uses it, and a finished sub-agent's ``agent-browser`` daemon.

A docker sandbox takes its screen down with it. An ssh host stays up, the screen's launcher runs in a session of its
own, and the gateway forgets the ssh environment (and with it how to reach the screen) when the sub-agent ends, so its
idle stop never finds the screen again: desktops ran for days (t_f593fad7).

Runs ON the host, standard library only: :func:`command` starts it with this file on stdin, and it detaches. It needs no
word from the gateway, so a screen whose gateway died stops too. argv: ``NAME ROOT WORKSPACES ENDED [GRACE_S TICK_S]``.

* Desktops under ROOT: one is in use while any process outside it has its display or X cookie (the bot's browser,
  agent-browser, cua-driver), relays its RFB socket (a viewer), or is an app opened from its dock. Unused for GRACE_S
  = stopped. A desktop that a systemd service runs is never touched, nor one with a KEEP_UP file: its profile has
  ``idle_stop_minutes: 0``. One watcher per ROOT (flock on the directory), whichever profile started it.
* Helpers, only with WORKSPACES: an ``agent-browser`` daemon of a finished delegation is ended. Its run is RUN_ENV in its
  environment; one from before that was set belongs to the runs its login scope is registered to
  (``~/.hermes-run/scopes``, terminal_backends.ssh). One that a job still running in its scope may be using is kept; the
  watcher started for that run (ENDED) stays until the job is gone.

Linux hosts only: it reads ``/proc``. On a macOS host there is no such desktop, and a helper left there is not ended.
"""
import glob
import os
import shlex
import signal
import sys
import time

NAME = "hermes-desktop-watch"
GRACE_S, TICK_S = 120.0, 5.0
HELPER_TICK_S = 30.0  # a watcher that waits only for a helper's job
ABSENT_AGE_S = 86400.0
KEEP_SUFFIX = ".keep.json"  # tools.delegate_pool_placement.KEEP_SUFFIX: its hand_back writes it once a child ended
KEEP_UP = "keep-up"  # in a desktop's directory, written by sandbox_host
DOCK_APPS = {"thunar", "mousepad"}  # launcher.sh's dock; a terminal's shell has a session of its own, so it counts anyway
RUN_ENV = "HERMES_BROWSER_RUN"  # the run (ssh control scope) that started an agent-browser: tools.browser_tool_session


def command(root, workspaces="", ended=""):
    """Shell command for the host; this file's text goes on its stdin."""
    return shlex.join(["python3", "-", NAME, root, workspaces, ended])


def source():
    with open(__file__, encoding="utf-8-sig") as fh:
        return fh.read()


def _read(path):
    try:
        with open(path, "rb") as fh:
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


class Proc:
    def __init__(self, pid):
        self.pid = pid
        stat = _read(f"/proc/{pid}/stat")
        self.comm = stat[stat.find("(") + 1:stat.rfind(")")]
        rest = stat[stat.rfind(")") + 2:].split()
        there = len(rest) > 19 and rest[0] != "Z"  # a zombie has ended: only its parent still has to notice
        self.ppid, self.sid, self.born = (int(rest[1]), int(rest[3]), rest[19]) if there else (0, 0, "")
        self.argv = _read(f"/proc/{pid}/cmdline").split("\0")
        self.env = dict(x.split("=", 1) for x in _read(f"/proc/{pid}/environ").split("\0") if "=" in x)
        self.cgroup = _read(f"/proc/{pid}/cgroup").strip().rpartition("::")[2]

    def signal(self, sig):
        """Only while the pid is still this process."""
        if self.born and Proc(self.pid).born == self.born:
            try:
                os.kill(self.pid, sig)
            except OSError:
                pass


def own_processes():
    """Every process of this login except this one."""
    found = {}
    for name in os.listdir("/proc"):
        try:
            if name.isdigit() and int(name) != os.getpid() and os.stat(f"/proc/{name}").st_uid == os.getuid():  # windows-footgun: ok — Linux ssh host
                found[int(name)] = Proc(int(name))
        except OSError:
            continue
    return {pid: p for pid, p in found.items() if p.born}


def log(text):
    try:
        os.makedirs(os.path.expanduser("~/.hermes-run"), mode=0o700, exist_ok=True)
        with open(os.path.expanduser("~/.hermes-run/desktop-watch.log"), "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S %z')} {text}\n")
    except OSError:
        pass


def end(procs):
    for p in procs:
        p.signal(signal.SIGTERM)
    until = time.monotonic() + 10
    while time.monotonic() < until and any(Proc(p.pid).born == p.born for p in procs):
        time.sleep(0.2)
    for p in procs:
        p.signal(signal.SIGKILL)  # windows-footgun: ok — Linux ssh host


def desktops(root, procs):
    """``{directory: launcher}`` of the live desktops this code's launcher started under ROOT."""
    found = {}
    for entry in os.scandir(root):
        if not entry.is_dir(follow_symlinks=False):
            continue
        pid = _read(f"{entry.path}/launcher.pid").split()
        p = procs.get(int(pid[0])) if pid and pid[0].isdigit() else None
        if p is None or p.sid != p.pid or "launcher.sh" not in p.argv or p.cgroup.endswith(".service"):
            continue
        try:
            if os.path.samefile(f"/proc/{p.pid}/cwd", entry.path):
                found[entry.path] = p
        except OSError:
            continue
    return found


def split_users(directory, launcher, procs):
    """``(the desktop's own processes, its users)``."""
    lines = _read(f"{directory}/env").splitlines()
    display = next((x[8:] for x in lines if x.startswith("DISPLAY=")), None)
    own, users = [], []
    for p in procs.values():
        shown = p.env.get("XAUTHORITY") == f"{directory}/Xauthority" or (display and p.env.get("DISPLAY") == display)
        # xfsettingsd --daemon leaves the launcher's session; everything else the desktop starts stays in it
        if p.sid == launcher.pid or (shown and p.comm == "xfsettingsd"):
            own.append(p)
            if p.comm.lower() in DOCK_APPS or any(a.startswith("--user-data-dir=") for a in p.argv):
                users.append(p)
        elif shown or f"{directory}/rfb.sock" in p.argv:
            users.append(p)
    return own, users


class Desktops:
    def __init__(self, root, grace):
        self.root, self.grace, self.unused = root, grace, {}

    def tick(self):
        """Stop what is unused for the grace; True while a desktop is left to watch."""
        procs = own_processes()
        live = {d: p for d, p in desktops(self.root, procs).items() if not os.path.exists(f"{d}/{KEEP_UP}")}
        for directory, launcher in live.items():
            own, users = split_users(directory, launcher, procs)
            if users:
                self.unused.pop(directory, None)
                continue
            key = (launcher.pid, launcher.born)
            seen = self.unused.get(directory)
            if seen is None or seen[0] != key:  # a new desktop in the same directory starts its own grace
                self.unused[directory] = (key, time.monotonic())
            elif time.monotonic() - seen[1] >= self.grace:
                log(f"stop desktop {directory}: launcher {launcher.pid}, no user for {int(self.grace)} s")
                end(own)
                if _read(f"{directory}/launcher.pid").split() != [str(launcher.pid)]:
                    continue  # started again meanwhile: these files are the new desktop's
                for name in ("env", "launcher.pid", "rfb.sock"):
                    try:
                        os.unlink(f"{directory}/{name}")
                    except OSError:
                        pass
        return bool(live)


def _age_s(p):
    return float(_read("/proc/uptime").split()[0]) - int(p.born) / os.sysconf("SC_CLK_TCK")


def _finished(run, workspaces, abandoned):
    """A delegation (``dlg-<slug>``) whose child ended: its workspace is dated for deletion. One that is not there was
    deleted later, or emptied and removed at the end, or belongs to a gateway with another workspace root: then only an
    ``abandoned`` helper counts, one of more than a day whose ssh connection is gone."""
    if not run.startswith("dlg-"):
        return False
    workspace = os.path.join(workspaces, "delegate-" + run[len("dlg-"):])
    if os.path.exists(workspace + KEEP_SUFFIX):
        return True
    return abandoned and not os.path.lexists(workspace)


def _tree(root, procs):
    tree, grew = {root.pid}, True
    while grew:
        more = {p.pid for p in procs.values() if p.ppid in tree} - tree
        tree, grew = tree | more, bool(more)
    return tree


def _runs(daemon, scope, boot):
    """The runs a browser daemon belongs to."""
    if daemon.env.get(RUN_ENV):
        return {daemon.env[RUN_ENV]}
    name = os.path.basename(scope)
    registers = glob.glob(os.path.expanduser(f"~/.hermes-run/scopes/*/{boot}_{name}")) if name.endswith(".scope") else []
    return {r.split("/")[-2] for r in registers}


def end_helpers(workspaces, root, ended=""):
    """End the browser daemons of finished delegations, ``ended`` among them whatever its workspace says; True while one
    of ``ended`` is kept for a job in its scope. Other runs' kept ones are their own watchers' to wait for."""
    procs = own_processes()
    marked = {p.pid for p in procs.values() if p.env.get("AGENT_BROWSER_DAEMON") == "1"}
    daemons = [procs[pid] for pid in marked if procs[pid].ppid not in marked]  # not the browser it started
    if not daemons:
        return False
    boot = _read("/proc/sys/kernel/random/boot_id").strip()
    idle = {d for p in daemons for d in _tree(p, procs)}
    if os.path.isdir(root):
        for directory, launcher in desktops(root, procs).items():
            idle |= {p.pid for p in split_users(directory, launcher, procs)[0]}
    kept = False
    for p in daemons:
        scope = p.cgroup.removesuffix("/loop").removesuffix("/cmds")
        runs = _runs(p, scope, boot)
        members = [q for q in procs.values() if (q.cgroup + "/").startswith(scope + "/")]
        abandoned = _age_s(p) > ABSENT_AGE_S and not any(q.comm.startswith("sshd") for q in members)
        if not runs or not all(r == ended or _finished(r, workspaces, abandoned) for r in runs):
            continue
        busy = [q for q in members if q.pid not in idle
                and not q.comm.startswith("sshd") and "hermes-mem" not in q.argv and NAME not in q.argv]
        if busy:
            kept = kept or ended in runs
            continue
        log(f"end agent-browser {p.pid} ({p.env.get('AGENT_BROWSER_SESSION', '?')}) of finished {', '.join(sorted(runs))}")
        end([procs[d] for d in _tree(p, procs)])
    return kept


def _lock(root):
    import fcntl  # health: allow PLC0415 -- the gateway imports this module too, and may run on Windows
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        if os.fstat(fd).st_uid == os.getuid():  # windows-footgun: ok — Linux ssh host
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
    except OSError:
        pass
    os.close(fd)
    return None


def watch(root, workspaces, ended="", grace=GRACE_S, tick=TICK_S):
    screens, tries = None, 0
    while True:
        helpers = bool(workspaces) and end_helpers(workspaces, root, ended)
        if screens is None and tries < 4:
            tries += 1  # a watcher that holds the lock sees a new desktop at its next tick, or has just decided to go
            if _lock(root) is not None:
                screens = Desktops(root, grace)
        left = screens.tick() if screens else tries < 4 and os.path.isdir(root)
        if not left and not helpers:
            return
        time.sleep(tick if left else HELPER_TICK_S)


def main(argv):
    if not os.path.isdir("/proc/self"):
        return  # not Linux
    if os.fork():  # windows-footgun: ok — Linux ssh host
        return
    os.setsid()  # windows-footgun: ok — Linux ssh host  detached-spawn: ok — ends with the last desktop it watches
    os.chdir("/")
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)
    watch(*argv[:3], *map(float, argv[3:5]))


if __name__ == "__main__" and sys.argv[1:2] == [NAME]:
    main(sys.argv[2:])
