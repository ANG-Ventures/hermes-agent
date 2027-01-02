"""Pool-host end of the stub's ssh connection to a worker loop that outlives it (``hermes_cli.kanban_loop_stub``).

The loop (``hermes_cli.kanban_loop_remote``) does not hang on the connection. It runs in a session of its own, under
a small supervisor (:func:`supervise`), and talks through the files of ``~/.hermes-worker/loops/<fence>/``, one
directory per run. The fence is ``<board>-<card>-<run id>`` (:data:`FENCE`): nothing else is ever joined to a path.

- ``req``: the loop appends its requests, one JSON line each;
- ``ans``: this process appends the stub's answers;
- ``log``: what the loop and its children print, through the supervisor, which bounds it (:class:`Kept`);
- ``heard``: its change time is this host's clock (:func:`clock_ns`) at the newest :data:`STAMP_SECONDS` stamp the
  stub has sent back. Only that proves the stub was there: a word that arrives late carries an old stamp. The loop
  starts no tool call once it is :data:`HOLD_SECONDS` old, and ends itself at :data:`ORPHAN_SECONDS`;
- ``live``: removed by the loop when its link closes. From then on it waits for no answer, and no request of the run
  is handed to the stub: one the loop was told was not answered is never applied later (:func:`_pieces`);
- ``why``: the loop's own word on why it ended itself;
- ``did``: a card-event helper's loop adds a line whenever a model call or a tool call begins or ends; the last one is
  what the stub is told of a run that is ended (:func:`did`). A worker's stays empty: its card has its transcript.
  Of this directory a helper in a box (``kanban_helper_box``) can write only ``req``, ``why`` and this;
- ``gate``, ``filter``, ``port`` and ``lane``, of such a helper only: the tool gate's proof, its system call filter, the
  port of its model lane on this host (0: none) and the socket that leads there;
- ``sound``: removed by whichever writer could not write (removing needs no space); the run then ends, and the stub
  is told why;
- ``cgroup``: the cgroup of the connection that started the run, where the login shell gave it one (:func:`own_scope`);
- ``lock``: held by the supervisor for as long as the loop runs and its output is read; holds the supervisor's pid;
- ``adopts`` and ``childless``: written by a supervisor that is the run's child subreaper, the first when it begins,
  the second last, once the kernel says it has no child left (:func:`_end_adopted`);
- ``asked`` and ``answered``: two FIFOs, rung after a line is appended to ``req`` and to ``ans``, so the other side
  reads it at once and not at its next look. A ring only wakes: what is lost of it costs one :data:`POLL_SECONDS`.

The loop's own thread enforces those limits, and a loop that is stopped or wedged enforces nothing. So its supervisor,
another process, reads ``heard`` too: at :data:`WATCH_SECONDS` it kills every process of the run (:func:`reap`). It
waits for that moment on a timer that goes on while the machine is suspended, so a host that wakes past it ends the
run first thing.

Each connection runs :func:`main` once. It says it is here, and its first input line is then the header: the fence,
how far the stub has read ``req`` and ``log``, the last answer it sent (appended again: the loop takes an answer once)
and, until the loop has said hello, the start. A start makes the directory by one rename and starts the loop; when the
directory is there already, the run has its loop and this connection only attaches. So one run has one loop, however
often a start arrives. Before it starts anything, a start ends every OLDER run of its card on this host
(:func:`_tidy`). After the header this process copies ``req`` and ``log`` to the stub from those offsets, each piece
under a line that says where it ends, and the stub's lines into ``ans``. When the connection ends it exits and the
loop goes on; the next connection resumes at the offsets it is given.

A run is over for the board only when this host has PROVEN it dead (:func:`end_run`): every process of it is gone.
There are three proofs, by what the host has:

- ``cgroup``: the run's cgroup holds no process, which also covers what left the loop's process group or session;
- ``reaper``: on Linux without such a cgroup. The supervisor is the child subreaper of the run: whatever loses its
  parent becomes the supervisor's child, whatever its session, environment or speed, so a supervisor the kernel gives
  no child any more had the last process of the run;
- ``scan``: neither (macOS, or a supervisor that was killed). No process of this account carries the run's fence in
  its environment (:data:`FENCE_ENV`). It misses a process that cleared its environment, and can miss a chain of
  processes that each start the next one and exit, which is gone from each place before it is looked at. On both Macs
  of the fleet it sees system binaries too (run there, macOS 27, System Integrity Protection off as the fleet has it).

None of them covers what a command had ANOTHER service start for it: ``systemd-run --user`` without ``--scope`` (every
Linux pool host lets a worker do that, and hermes-home's ``detached-run.py --pool`` does so on purpose), ``docker``,
``at`` and ``cron``, a tmux server that ran before, ``ssh`` to another machine. Such a job was never a child of the
run, carries no name of it and outlives it. It has no board access: what it may still do is write where the card's
next run works.

The supervisor's lock, a missing directory and a stop that was only written prove nothing. A stop (a header, or a
line down the connection) is answered with that proof or with ``dead: false``.
When the lock is free and both files are read to their end, this process says so, and once the stub answers that it
has all of it, ends what the run left behind, proves it, removes the directory and exits :data:`GONE`: the only way
the stub learns the run is dead. Without that answer the directory stays for the next connection
(:data:`STALE_SECONDS` at most), so output is never removed unread. One case exits otherwise: a loop that ended
before its first request refused the start, and the connection that started it exits with the loop's own code.

A header may say ``tied`` (the stub of a dispatcher that does not wait for that proof, see the stub): when that
connection ends, for whatever reason, this process ends the run with it (:func:`main`).

Standard library only: this is what every connection waits for.
"""
from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Collection, Iterator, Optional

from hermes_cli import kanban_helper_box

GONE = 93                   # exit code: this host proved the run dead (97 is the worker-key guard's)
ORPHAN_SECONDS = 15 * 60    # a loop whose stub has proven nothing for this long ends itself
WATCH_SECONDS = ORPHAN_SECONDS + 20     # and one that has not by then is killed, with all of its run, by its supervisor
HOLD_SECONDS = 75           # and for this long: it starts no tool call until the stub proves it is there again
FENCE_ENV = "HERMES_KANBAN_LOOP_FENCE"      # in the environment of every process of a run: its directory. Internal, not a setting
STAMP_SECONDS = 5           # how often this process sends the stub a stamp of this host's clock to send back
STALE_SECONDS = 24 * 3600   # a directory nothing came back for is removed by a later start
POLL_SECONDS = 0.05         # how soon a new request of the loop's, or its answer, is seen when its ring was lost
IDLE_SECONDS = 0.5          # how often the supervisor looks round when nothing wakes it
LOOK_SECONDS = 0.5          # how often the attach asks whether the loop still runs, and whether it is still the newest
ACK_SECONDS = 30            # for the stub to say it has read to the end, before the directory is removed
STOP_SECONDS = 8            # a loop told to stop has this long to end itself and what it started; then all of it is killed
KILL_SECONDS = 5            # and the kill this long to leave nothing: after that the run is not proven dead
DRAIN_SECONDS = 20          # after the loop itself ended: for a child that still holds its output open to close it
LOG_HEAD = 32 << 20         # of the loop's output the first 32 MiB are kept as they come,
LOG_TAIL = 8 << 20          # and of the rest the last 8 MiB, written when the output ends
CHUNK = 1 << 16
WHY_MAX = 2_000             # characters read of a loop's word on why it ended
FENCE = re.compile(r"([0-9a-f]{12})-(t_[0-9a-z]{1,16})-([0-9]{1,12}|pid[0-9]{1,10})")     # board, card, run
_BOOT = "import sys; sys.path.insert(0, sys.argv.pop()); from hermes_cli.kanban_loop_remote import main; main()"
_SCOPE = re.compile(r"(/.*/fleetwork-session-[^/]+\.scope)(/loop)?")    # the connection's own cgroup, whole or split
_SUPERVISE = "import sys; sys.path.insert(0, sys.argv.pop(1)); from hermes_cli.kanban_loop_attach import supervise; supervise()"


class Reader:
    """Lines and counted bytes from a descriptor, with no read-ahead a ``select`` cannot see."""

    def __init__(self, fd: int):
        self.fd, self.buf, self.eof = fd, bytearray(), False

    def _fill(self, wait: Optional[float]) -> bool:
        if self.eof or not select.select([self.fd], [], [], wait)[0]:
            return False
        data = os.read(self.fd, CHUNK)
        self.eof = not data
        self.buf += data
        return bool(data)

    def line(self, wait: Optional[float] = None) -> Optional[bytes]:
        """The next whole line; None at the end of input, or when ``wait`` seconds bring no more of it."""
        while b"\n" not in self.buf:
            if not self._fill(wait):
                return None
        line, _, rest = bytes(self.buf).partition(b"\n")
        self.buf = bytearray(rest)
        return line

    def take(self, count: int) -> Optional[bytes]:
        """Exactly ``count`` bytes; None when the input ends first."""
        while len(self.buf) < count:
            if not self._fill(None):
                return None
        data, self.buf = bytes(self.buf[:count]), self.buf[count:]
        return data


#: All that a card-event helper's loop, its supervisor and its box are started with of this connection's environment: what
#: ``fleet-worker-shell`` (hermes-home) and ``kanban_loop_stub.boot_remote`` set that a turn there uses. A list of what
#: may pass, because the helper reads text people outside the fleet wrote and its shell can read the environment every
#: process around it was STARTED with (``/proc/<pid>/environ``); unsetting a name later does not take it out of there.
#: Not in it: the host's secrets-service token, and every name nobody thought of. Git refuses to run when
#: ``GIT_CONFIG_COUNT`` is more than the pairs here: a sixth pair of that shell needs its two names added.
HELPER_ENV = (
    "HOME", "USER", "LOGNAME", "SHELL", "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM", "TMPDIR", "BASH_ENV",
    "HERMES_HOME", "HERMES_DISABLE_LAZY_INSTALLS", "FLEET_WORKER_SESSION", "FLEET_GH_WORKER_DRAFT_CONF", "FLEET_GH_REAL",
    "TEST_GATE_POOL_CLIENT", "TEST_GATE_REMOTE", "OP_BIOMETRIC_UNLOCK_ENABLED",
    "XDG_CACHE_HOME", "UV_CACHE_DIR", "PIP_CACHE_DIR", "PRE_COMMIT_HOME", "npm_config_cache",
    "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "GIT_CONFIG_COUNT",
    *(f"GIT_CONFIG_{part}_{n}" for n in range(5) for part in ("KEY", "VALUE")))


def loop_environ(start: dict) -> dict[str, str]:
    """What a run's supervisor, and through it the loop, is started with: a worker's has this connection's whole
    environment, a card-event helper's only :data:`HELPER_ENV`."""
    return {n: os.environ[n] for n in HELPER_ENV if n in os.environ} if start.get("helper") else dict(os.environ)


def loop_argv(at: Path) -> list[str]:
    """argv of the loop for the run directory ``at``, from this process's own generation: its interpreter and the
    checkout it imports from."""
    return [sys.executable, "-P", "-c", _BOOT, str(at), sys.path[0]]


def running(lock: int) -> bool:
    """Whether a loop's supervisor holds ``lock``. Asked with a shared lock, given back at once: those who ask never
    stand in each other's way, and none of them is ever taken for the supervisor."""
    import fcntl    # here, not at the top: the stub imports this module on any board host, and Windows has none
    try:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EWOULDBLOCK, errno.EACCES):
            return True
        raise
    fcntl.flock(lock, fcntl.LOCK_UN)
    return False


def say(directory: Path, word: dict) -> None:
    """Append one line to a loop's answers; a line cut off by a dead connection is closed first."""
    with open(directory / "ans", "ab+") as ans:
        if ans.tell():
            ans.seek(-1, os.SEEK_END)
            if ans.read(1) != b"\n":
                ans.write(b"\n")
        ans.write(json.dumps(word).encode() + b"\n")


def bell(directory: Path, name: str) -> int:
    """One of a run's two FIFOs, open both ways: it is never at its end, and no open or ring of it waits."""
    return os.open(directory / name, os.O_RDWR | os.O_NONBLOCK)


def ring(fd: int) -> None:
    with contextlib.suppress(BlockingIOError):      # full of rings nobody took: the next look finds the line
        os.write(fd, b"!")


def rung(fd: int, seconds: float, *others: int) -> None:
    """Wait for a ring, or for input on one of ``others``, for ``seconds`` at most. The rings are taken."""
    if fd in select.select([fd, *others], [], [], seconds)[0]:
        with contextlib.suppress(BlockingIOError):  # another connection of the run took them
            os.read(fd, CHUNK)


def fault(directory: Path) -> None:
    """Record that a write of this run failed. Removing a file needs no space, so a full disk can still say it."""
    with contextlib.suppress(OSError):
        os.unlink(directory / "sound")


def _free(lock: int, seconds: float) -> bool:
    """Whether ``lock`` comes free within ``seconds``: the loop is gone and its output is read."""
    until = time.monotonic() + seconds
    while running(lock):
        if time.monotonic() >= until:
            return False
        time.sleep(0.1)
    return True


def clock_ns() -> int:
    """This host's clock for what the stub proves: it cannot be set, and it goes on while the machine is suspended
    (``time.monotonic`` stops then on Linux and macOS, so a loop that slept through its limits would wake inside
    them)."""
    return time.clock_gettime_ns(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC))


def _boot() -> str:
    with contextlib.suppress(OSError):
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    return ""


def own_scope() -> str:
    """``<boot id> <directory>`` of this connection's own cgroup, where the login shell gave it one (hermes-home
    ``fleet-worker-shell``: ``fleetwork-session-<N>.scope``, whole or split into ``loop`` and ``cmds``); empty on any
    other host. What the connection starts stays in it, whatever process group or session it moves to."""
    try:
        own = Path("/proc/self/cgroup").read_text(encoding="ascii").strip().removeprefix("0::")
    except OSError:
        return ""
    found, boot = _SCOPE.fullmatch(own), _boot()
    return f"{boot} /sys/fs/cgroup{found[1]}" if found and boot else ""


def _scope(at: Path) -> Optional[Path]:
    """The run's cgroup, from the file its start wrote. None when it has none, and when the host was restarted
    since: nothing of the run outlived that, and the name may be another connection's now."""
    try:
        boot, _, path = (at / "cgroup").read_text(encoding="utf-8-sig").strip().partition(" ")
    except OSError:
        return None
    return Path(path) if path and boot == _boot() else None


def _members(scope: Path) -> set[int]:
    """Pids in ``scope`` and every cgroup under it; none when it is gone, as it is once its last process is."""
    pids: set[int] = set()
    for procs in scope.glob("**/cgroup.procs"):
        with contextlib.suppress(OSError, ValueError):
            pids.update(map(int, procs.read_text(encoding="ascii").split()))
    return pids


def carried() -> dict[str, set[int]]:
    """Run directory -> pids, for every process of this account that has :data:`FENCE_ENV` in its environment. Raises
    when the processes cannot be listed: then nothing is proven."""
    mark, found = FENCE_ENV.encode() + b"=", {}
    if os.path.isdir("/proc/self"):
        own = []
        for entry in os.scandir("/proc"):
            if entry.name.isdigit():
                with contextlib.suppress(OSError):      # another account's, or gone since
                    own.append((entry.name, Path(entry.path, "environ").read_bytes().split(b"\0")))
    else:       # macOS: ps shows the environment of this account's processes after the command
        listing = subprocess.run(["ps", "-axwwE", "-o", "pid=,command="], capture_output=True, check=True, timeout=30).stdout
        own = [(pid, rest.split()) for pid, _, rest in (line.strip().partition(b" ") for line in listing.splitlines())]
    for pid, names in own:
        for name in names:
            if name.startswith(mark) and pid.isdigit():
                found.setdefault(name[len(mark):].decode("ascii", "replace"), set()).add(int(pid))
    return found


def _line() -> set[int]:
    """This process and its ancestors: the connection that ends a run is not what it ends."""
    pids, pid = {os.getpid(), os.getppid()}, os.getppid()
    while pid > 1:
        try:
            pid = int(Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace").rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
        pids.add(pid)
    return pids


def _left(at: Path, fence: str) -> set[int]:
    """Every process of the run but :func:`_line`: what its cgroup holds, and what carries its directory's name."""
    scope = _scope(at)
    return ((_members(scope) if scope else set()) | carried().get(str(at), set())) - _line()


def reap(at: Path, fence: str, grace: float = 0) -> bool:
    """End every process of the run (:func:`_left`): SIGTERM once each, SIGKILL from ``grace`` seconds on, until none
    is left. False when some still live :data:`KILL_SECONDS` after that. The loop ends its own run through this, and
    so does a connection that must prove it dead. One look that finds none proves nothing: a process that forked
    and exited while the list was read is in neither half of it. None is left when two looks in a row find none,
    the second after every kill of the first that found some has been sent."""
    began, termed, empty = time.monotonic(), set(), 0
    while True:
        left = _left(at, fence)
        empty = 0 if left else empty + 1
        if empty == 2:
            return True
        age = time.monotonic() - began
        if left and age > grace + KILL_SECONDS:
            return False
        scope = _scope(at)
        if age >= grace and scope is not None and not _line() & _members(scope):
            with contextlib.suppress(OSError):      # the kernel's own: none of them can fork away from it
                (scope / "cgroup.kill").write_text("1", encoding="ascii")
        for pid in left:
            if age >= grace or pid not in termed:
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL if age >= grace else signal.SIGTERM)  # windows-footgun: ok — a run's processes are on a pool host, which is POSIX
                termed.add(pid)
        time.sleep(0.1)


def end_run(root: Path, fence: str, grace: float = 0) -> Optional[str]:
    """End the run and prove it dead. A loop that still runs is told to stop and given ``grace`` seconds to end
    itself and what it started; then every process of the run is killed (:func:`reap`). Returns the proof, or None
    while something of it lives: ``cgroup``, ``reaper`` or ``scan`` (the module's docstring). The scan is made for
    every one of them: it also finds what was moved out of the cgroup. Needs no directory: one that was removed under
    a working loop is still named in its processes."""
    at = root / fence
    with contextlib.suppress(OSError):
        lock = os.open(at / "lock", os.O_RDWR)
        try:
            if grace and running(lock):
                with contextlib.suppress(OSError):      # a full disk: the kill needs no stop line
                    say(at, {"stop": True})
                _free(lock, grace)
            if running(lock) and (at / "adopts").exists():
                # Its supervisor kills the loop and then whatever comes back to it, and it alone can tell that nothing
                # is left: killed here with the rest, it would leave that to a scan. So while it is at it, no proof.
                with contextlib.suppress(OSError, ValueError):
                    pid = int(os.pread(lock, 32, 0))
                    os.kill(pid, signal.SIGTERM)
                    os.kill(pid, signal.SIGCONT)  # windows-footgun: ok — pool hosts are POSIX
                _free(lock, KILL_SECONDS)
                if running(lock):
                    return None
        finally:
            os.close(lock)
    if not reap(at, fence):
        return None
    return "cgroup" if _scope(at) is not None else "reaper" if (at / "childless").exists() else "scan"


class Kept:
    """The loop's output as ``log`` keeps it: the first :data:`LOG_HEAD` bytes as they come; of what follows only the
    last :data:`LOG_TAIL`, written at the end under a line that says how many bytes were dropped between the two."""

    def __init__(self, log: int, directory: Path):
        self.log, self.directory, self.room = log, directory, LOG_HEAD
        self.tail, self.dropped, self.failed = bytearray(), 0, False

    def take(self, data: bytes) -> None:
        self._write(data[:self.room])
        self.tail += data[self.room:]
        self.room -= min(self.room, len(data))
        if (over := len(self.tail) - LOG_TAIL) > 0:
            del self.tail[:over]
            self.dropped += over

    def end(self) -> None:
        if self.dropped:
            self._write(f"\n[loop output: {self.dropped} bytes were dropped here; this log keeps the first "
                        f"{LOG_HEAD} bytes and the last {LOG_TAIL}]\n".encode())
        self._write(bytes(self.tail))

    def _write(self, data: bytes) -> None:
        try:
            while data and not self.failed:
                data = data[os.write(self.log, data):]
        except OSError:
            self.failed = True
            fault(self.directory)


def supervise() -> None:
    """Parent of one run's loop, in a session of its own: ``argv`` is the run's directory, then the loop's argv. It
    holds the run's lock (inherited), reads everything the loop and its children print from one pipe into ``log``
    (:class:`Kept`), and exits with the loop's code. The pipe ends when its last writer closes it, so a child that
    outlives the loop is read to its end too, for :data:`DRAIN_SECONDS` at most. SIGTERM, or a failed write of the
    log, kills the loop's process group: only while the loop is not reaped, when that group is certainly its own.

    It is also the watch on the loop's own limit. The loop ends its run :data:`ORPHAN_SECONDS` after its stub last
    proved it was there, but only a loop that runs can: one that is stopped or wedged would work on, through the
    commands it started, beside the card's next run. Once ``heard`` is :data:`WATCH_SECONDS` old and the loop is
    still there, this process kills every process of the run (:func:`reap`), the loop among them."""
    at, told = Path(sys.argv[1]), []
    born = clock_ns()
    signal.signal(signal.SIGTERM, lambda *_: told.append(True))
    adopts, alarm = _adopt(at), _Alarm()
    source, sink = os.pipe()
    with contextlib.suppress(FileNotFoundError):
        if port := int((at / "port").read_text(encoding="utf-8-sig")):      # its own process: what the box sends it breaks only it
            subprocess.Popen(kanban_helper_box.lane_argv(port), cwd=at, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
    # The loop leads its own group: it ends that group itself on a stop. Its input is this process's: the start.
    loop = subprocess.Popen(sys.argv[2:], stdout=sink, stderr=sink, start_new_session=True)  # detached-spawn: ok — see above
    os.close(sink)
    kept = Kept(os.open(at / "log", os.O_WRONLY | os.O_APPEND), at)
    left: Optional[float] = None            # when the loop itself ended
    while source >= 0 or left is None:
        if left is None and loop.poll() is not None:
            left = time.monotonic()
        if adopts:
            _bury(loop.pid)
        if left is None and (told or kept.failed):
            with contextlib.suppress(OSError):
                os.killpg(loop.pid, signal.SIGKILL)  # windows-footgun: ok — pool hosts are POSIX
        if left is None and _unheard(at, born) > WATCH_SECONDS:
            _watch_ends(at)
        if left is not None and (told or time.monotonic() - left > DRAIN_SECONDS):
            break
        alarm.at(at, born)
        fds = [fd for fd in (source, alarm.fd) if fd >= 0]
        ready = select.select(fds, [], [], IDLE_SECONDS if source >= 0 else 0.1)[0]
        if source in ready:
            if data := os.read(source, CHUNK):
                kept.take(data)
            else:
                os.close(source)
                source = -1
    kept.end()
    if adopts:
        _end_adopted()
        with contextlib.suppress(OSError):      # its directory was removed, or a full disk: the scan has to do
            (at / "childless").touch()
    sys.exit(loop.returncode if loop.returncode >= 0 else 128 - loop.returncode)


def _adopt(at: Path) -> bool:
    """Make this process the child subreaper of everything it starts (Linux): a process whose parent ends becomes its
    child, not init's. False where there is no such thing."""
    if not Path("/proc/thread-self/children").exists():
        return False
    import ctypes
    adopts = ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) == 0       # PR_SET_CHILD_SUBREAPER
    if adopts:
        (at / "adopts").touch()
    return adopts


def _bury(loop: int) -> None:
    """Take the exit of every child that has ended, but the loop's own, which its ``Popen`` waits for."""
    with contextlib.suppress(ChildProcessError):
        while (ended := os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)) and ended.si_pid != loop:
            os.waitpid(ended.si_pid, 0)


def _descendants(pid: int) -> Iterator[int]:
    """The processes below ``pid`` as the kernel lists them now, each before its own children."""
    below = [pid]
    while below:
        for listed in Path(f"/proc/{below.pop()}/task").glob("*/children"):
            with contextlib.suppress(OSError):
                children = [int(child) for child in listed.read_text(encoding="ascii").split()]
                below += children
                yield from children


def _kill_descendants() -> None:
    for pid in _descendants(os.getpid()):
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)  # windows-footgun: ok — Linux only


def _end_adopted() -> None:
    """Kill what is left below this process until the kernel says it has no child, which with :func:`_adopt` means
    no process of the run is left: one cannot start another and slip away between two looks. No pause between two
    tries at first: such a chain lives a moment in each process. What no kill ends keeps this process, and its lock."""
    began = time.monotonic()
    while True:
        _kill_descendants()
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            return
        if time.monotonic() - began > KILL_SECONDS:
            time.sleep(IDLE_SECONDS)


class _Alarm:
    """A descriptor that is readable once the run's stub has proven nothing for :data:`WATCH_SECONDS`, on the clock
    that goes on while the machine is suspended. A ``select``'s own timeout stands still then, so a host that woke
    past the limit gave the run up to half a second more. Without timer descriptors (macOS, Python before 3.13) that
    is still so."""

    def __init__(self) -> None:
        self.fd, self._set = -1, 0
        if hasattr(os, "timerfd_create") and hasattr(time, "CLOCK_BOOTTIME"):
            self.fd = os.timerfd_create(time.CLOCK_BOOTTIME, flags=os.TFD_NONBLOCK | os.TFD_CLOEXEC)

    def at(self, directory: Path, born: int) -> None:
        """Set it by the newest proof. Setting it again takes back that it went off."""
        if self.fd < 0:
            return
        try:
            due = max(os.stat(directory / "heard").st_mtime_ns, born) + int(WATCH_SECONDS * 1e9) + 1_000_000
        except OSError:                             # the directory is gone, and that alone ends nothing
            due = 0                                 # off
        if due != self._set:
            os.timerfd_settime_ns(self.fd, flags=os.TFD_TIMER_ABSTIME, initial=due)
            self._set = due
        else:
            with contextlib.suppress(BlockingIOError):
                os.read(self.fd, 8)                 # it went off and was acted on: quiet until it is set again


def _unheard(at: Path, born: int) -> float:
    """Seconds since the run's stub last proved it was there, as the loop counts them: before its first proof, since
    the supervisor began. 0 when ``heard`` cannot be read: the directory is gone, and that alone ends nothing."""
    try:
        return (clock_ns() - max(os.stat(at / "heard").st_mtime_ns, born)) / 1e9
    except OSError:
        return 0.0


def _watch_ends(at: Path) -> None:
    """The loop did not end its run at its limit: end it for it. ``live`` goes first, as when the loop closes its
    link, so no request of the run is handed to a stub that comes back; then every process of the run is killed,
    what is below this process first: that list is read in a moment, the scan of a whole host is not. A kill that
    leaves something is tried again at the supervisor's next look."""
    with contextlib.suppress(OSError):
        os.unlink(at / "live")
    _kill_descendants()
    with contextlib.suppress(OSError):
        if not _read_why(at):       # a box has the file from its start
            (at / "why").write_text(f"its stub proved nothing for {ORPHAN_SECONDS // 60} minutes and it did not end "
                                    "itself, so its supervisor killed it", encoding="utf-8")
    with contextlib.suppress(OSError):          # the list of processes could not be read: again at the next look
        reap(at, at.name)


def _discard(directory: Path) -> None:
    """Remove one run's directory, or one a start left unfinished: only directly under a ``loops`` root."""
    if directory.parent.name == "loops" and directory.parent.parent.name == ".hermes-worker":
        shutil.rmtree(directory, ignore_errors=True)


def older(name: str, than: str) -> bool:
    """Whether fence ``name`` is an earlier run of the card and board of fence ``than``. Run ids are compared as
    numbers; a run named by its stub's pid has no place in that order and is never older."""
    one, other = FENCE.fullmatch(name), FENCE.fullmatch(than)
    return bool(one and other and one.group(1, 2) == other.group(1, 2)
                and one[3].isdigit() and other[3].isdigit() and int(one[3]) < int(other[3]))


def _tidy(root: Path, keep: str, beside: Collection[str] = ()) -> None:
    """Before a start: make the root, end every OLDER run of this card on this host and wait until it is proven
    dead (a run that was reclaimed while its stub was away; one whose directory is gone is found by its processes),
    or refuse the start. Then remove directories nothing came back for. ``keep`` is the fence of the start itself:
    when its loop runs already this connection attaches to it. A newer run is never touched: a start can arrive
    late. ``beside``: the fences of runs the operator let this one start beside. Each is ended like the others, and
    does not refuse the start when that cannot be proven."""
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    named = {Path(at).name for at in carried() if Path(at).parent == root}       # runs whose directory may be gone
    for name in sorted({d.name for d in root.iterdir()} | named):
        directory = root / name
        if name == keep:
            continue
        if older(name, keep):
            if end_run(root, name, STOP_SECONDS) is None:
                if name not in beside:
                    raise SystemExit(f"loop host: the older run {name} could not be ended; nothing was started")
                print(f"loop host: the older run {name} could not be ended; started beside it on the operator's word",
                      file=sys.stderr, flush=True)
            continue
        with contextlib.suppress(OSError):
            if name.startswith("."):                # a start that is under way, or one that died there
                if time.time() - directory.stat().st_mtime > STALE_SECONDS:
                    _discard(directory)
                continue
            lock = os.open(directory / "lock", os.O_RDWR)
            try:
                stale = not running(lock) and time.time() - (directory / "ans").stat().st_mtime > STALE_SECONDS
            finally:
                os.close(lock)
            if stale and end_run(root, name) is not None:
                _discard(directory)


def start(root: Path, at: Path, head: dict) -> Optional[subprocess.Popen]:
    """Start the run's loop unless it has one: the rename is the fence. Returns the supervisor this call started."""
    helper = head["start"].get("helper")
    box = bool(helper) and helper.get("boxed") is not False     # it gets no login of this account
    held, proof = (), b""
    if box:
        kanban_helper_box.require()
        gate, proof = kanban_helper_box.hold_gate()
        held = (gate,)
    _tidy(root, at.name, head["start"].get("beside", ()))
    new = Path(tempfile.mkdtemp(prefix=".new-", dir=root))
    lock = os.open(new / "lock", os.O_CREAT | os.O_RDWR, 0o600)
    import fcntl                            # here, not at the top: see ``running``
    fcntl.flock(lock, fcntl.LOCK_EX)        # taken before the directory has its name: it is never seen without a lock
    for name in ("req", "ans", "sound", "heard", "live", "did"):
        os.close(os.open(new / name, os.O_CREAT | os.O_WRONLY, 0o600))
    for name in ("asked", "answered"):
        os.mkfifo(new / name, 0o600)
    (new / "cgroup").write_text(own_scope(), encoding="utf-8")
    if box:
        (new / "why").touch(0o600)
        (new / kanban_helper_box.FILTER).write_bytes(kanban_helper_box.socket_filter())
        (new / kanban_helper_box.PROOF).write_bytes(proof)
        (new / "port").write_text(str(int(helper.get("lane") or 0)), encoding="utf-8")
    os.utime(new / "heard", ns=(0, 0))      # nothing is proven yet: the loop's first tool call waits for a stamp
    log = os.open(new / "log", os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    try:
        try:
            os.rename(new, at)
        except OSError:                     # the name is taken: this run has its loop already
            _discard(new)
            return None
        command = kanban_helper_box.boxed(at, loop_argv(at)) if box else loop_argv(at)
        # The loop must outlive this connection. It ends itself ORPHAN_SECONDS after its stub last proved it is there.
        loop = subprocess.Popen(
            [sys.executable, "-P", "-c", _SUPERVISE, sys.path[0], str(at), *command], stdin=subprocess.PIPE,
            stdout=log, stderr=log, pass_fds=(lock, *held), env={**loop_environ(head["start"]), FENCE_ENV: str(at)},
            start_new_session=True)  # detached-spawn: ok — see above: outliving the connection is the point
        os.pwrite(lock, str(loop.pid).encode(), 0)
        assert loop.stdin is not None
        with contextlib.suppress(BrokenPipeError):  # the loop ended before it read: the attach says it is gone
            loop.stdin.write(json.dumps(head["start"]).encode() + b"\n")
            loop.stdin.close()
        return loop
    finally:
        for fd in (lock, log, *held):
            os.close(fd)


def _pieces(req, log, at: Path, waits: bool) -> Iterator[bytes]:
    """What the loop wrote since the last call, as it goes to the stub: whole request lines only. A request goes
    only while the loop waits for its answer (``waits``: it runs, and ``live`` is there) and the stub has just proven
    it is there (``heard``): then the loop does not give it up for ``ORPHAN_SECONDS - HOLD_SECONDS``. One the loop
    gave up, or died over, is dropped; one that meets a stub not proven yet waits here."""
    proven = clock_ns() - os.stat(at / "heard").st_mtime_ns <= HOLD_SECONDS * 10 ** 9
    while (line := req.readline()).endswith(b"\n"):
        if not (waits and (at / "live").exists()):
            continue
        if not proven:
            break
        yield json.dumps({"at": req.tell()}).encode() + b"\n" + line
    req.seek(-len(line), os.SEEK_CUR)       # a line still being written, or held back, is read from its start next time
    while data := log.read(CHUNK):
        yield json.dumps({"log": len(data), "at": log.tell()}).encode() + b"\n" + data


def _credit(at: Path, stamp: Any) -> None:
    """The stub sent ``stamp`` back: it was there when this host's clock said so. Never a time yet to come, and never
    back: a stamp that arrives late moves nothing."""
    heard = at / "heard"
    if type(stamp) is int and os.stat(heard).st_mtime_ns < stamp <= clock_ns():
        os.utime(heard, ns=(stamp, stamp))


def did(at: Path) -> dict[str, Any]:
    """``{"did": ...}``, what the run's helper had done by now: its counts, and what it waits on (``kanban_helper_remote.
    Clock``). Empty for a worker's run, and when the file cannot be read: that must not keep a run from its end."""
    with contextlib.suppress(OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        with open(at / "did", "rb") as file:
            file.seek(max(os.fstat(file.fileno()).st_size - CHUNK, 0))
            done = json.loads(file.read().rpartition(b"\n")[0].rpartition(b"\n")[2])      # the last whole line
        waits = [f"{what} for {(clock_ns() - since) / 1e9:.1f} s" for what, since in done.pop("waits")]
        return {"did": {**done, "waited_on": ", ".join(waits) or f"nothing, after {done['last']}"}}
    return {}


def _prove(root: Path, fence: str, out, grace: float = 0) -> Optional[str]:
    """:func:`end_run`, and its result to the stub in one line: ``dead`` with the proof, or not dead. What the run had
    done goes first: its end changes that, and can take longer than the stub waits. A stub that is gone by then does
    not keep the run from its end."""
    if done := did(root / fence):
        with contextlib.suppress(OSError):
            out.write(json.dumps(done).encode() + b"\n")
            out.flush()
    proof = end_run(root, fence, grace)
    word: dict[str, Any] = {"dead": proof is not None, "proof": proof}
    with contextlib.suppress(OSError):
        word["log_size"] = (root / fence / "log").stat().st_size
    out.write(json.dumps(word).encode() + b"\n")
    out.flush()
    return proof


def _read_why(at: Path) -> str:
    with contextlib.suppress(OSError):
        with open(at / "why", encoding="utf-8-sig", errors="replace") as why:      # a box can write megabytes there
            return why.read(WHY_MAX).strip()
    return ""


def _finish(root: Path, fence: str, stub: Reader, out) -> bool:
    """The loop has ended and all it wrote is read: say so, with why it ended. Once the stub answers that it has it
    all, end what is left of the run, prove it dead and remove its files. False when the stub did not answer or
    something of the run lives on: the files are kept for the next connection, which asks again."""
    at = root / fence
    word = {"gone": True, "why": _read_why(at), **did(at)}
    if not (at / "sound").exists():
        word["fault"] = f"a write to {at} on {os.uname().nodename} failed: its disk is full or over a limit"
    out.write(json.dumps(word).encode() + b"\n")
    out.flush()
    while (line := stub.line(ACK_SECONDS)) is not None and not json.loads(line).get("done"):
        pass
    if line is None or _prove(root, fence, out) is None:
        return False
    _discard(at)
    return True


def attach(root: Path, fence: str, head: dict, stub: Reader, loop: Optional[subprocess.Popen] = None) -> int:
    """Carry the run's files to the stub and its answers back, until the connection or the run ends. A loop this
    connection started (``loop``) that ended before it asked anything refused the start: its own exit code says why.
    A stop, as the header or as a line, ends the run and is answered with the proof that it is dead, or with
    ``dead: false``. A run with no directory is asked of its processes."""
    out, at = sys.stdout.buffer, root / fence
    if head.get("stop"):
        _prove(root, fence, out, STOP_SECONDS)
        return 0
    try:
        lock = os.open(at / "lock", os.O_RDWR)
    except FileNotFoundError:
        return GONE if _prove(root, fence, out) else 0
    if head.get("resend") and (at / "sound").exists() and running(lock):
        try:
            say(at, head["resend"])
        except OSError:                         # the loop will never hear it: the run ends, and the stub reads why below
            fault(at)
            end_run(root, fence)
    mine = os.urandom(8).hex()
    (at / "relay").write_text(mine, encoding="utf-8")   # a connection that is still open somewhere gives way to this one
    out.write(json.dumps({"attached": True, "running": running(lock)}).encode() + b"\n")
    gone, looked, stamped = False, float("-inf"), float("-inf")
    asked, answered = bell(at, "asked"), bell(at, "answered")   # open until this process ends, which is soon after
    with open(at / "req", "rb") as req, open(at / "log", "rb") as log, open(at / "ans", "ab") as ans:
        req.seek(head["req_at"])
        log.seek(head["log_at"])
        while True:
            moved = False
            if time.monotonic() - stamped >= STAMP_SECONDS:
                stamped = time.monotonic()
                out.write(json.dumps({"stamp": clock_ns()}).encode() + b"\n")
            for piece in _pieces(req, log, at, running(lock)):
                out.write(piece)
                moved = True
            out.flush()
            if not moved:
                rung(asked, POLL_SECONDS, stub.fd)
            while (line := stub.line(0)) is not None:
                word = json.loads(line)
                if word.get("stop"):
                    _prove(root, fence, out, STOP_SECONDS)
                    return 0
                if "beat" in word:
                    _credit(at, word["beat"])
                else:
                    try:
                        ans.write(line + b"\n")
                        ans.flush()
                        ring(answered)
                    except OSError:             # the loop will never hear this answer: the run ends here
                        fault(at)
                        end_run(root, fence)
                        return 0
                moved = True
            if stub.eof:
                return 0
            if moved:
                continue
            if gone:                            # and nothing was left to read after it went
                refused = loop.wait() if loop is not None and not req.tell() else 0
                return (refused if refused > 0 else GONE) if _finish(root, fence, stub, out) else 0
            if time.monotonic() - looked >= LOOK_SECONDS:
                looked = time.monotonic()
                if (at / "relay").read_text(encoding="utf-8-sig") != mine:
                    return 0
                gone = not running(lock)


def main() -> None:
    sys.stdout.buffer.write(b'{"here": true}\n')      # before the header is read: a stub that never sees this sent no start
    sys.stdout.buffer.flush()
    stub = Reader(0)
    head = json.loads(stub.line() or b"{}")
    fence = str(head.get("fence"))
    if not FENCE.fullmatch(fence):          # before it is joined to any path
        raise SystemExit(f"loop host: {fence[:80]!r} is not a run's fence; nothing was started, stopped or read")
    root = Path.home() / ".hermes-worker" / "loops"
    loop = start(root, root / fence, head) if "start" in head else None
    if head.get("tied"):                        # this process is told to end as its connection does: not past the run
        for signum in (signal.SIGTERM, signal.SIGHUP):  # windows-footgun: ok — a pool host is POSIX
            signal.signal(signum, lambda *_: sys.exit(0))
    try:
        with contextlib.suppress(BrokenPipeError):
            sys.exit(attach(root, fence, head, stub, loop))
    finally:
        if head.get("tied"):                    # nothing waits for this host's proof: the run ends with its connection
            with contextlib.suppress(OSError):
                end_run(root, fence, STOP_SECONDS)
    os._exit(0)                                 # the connection is gone: nothing more can be written to it
