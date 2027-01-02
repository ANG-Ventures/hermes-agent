"""What a card-event helper sees of its pool host: its run, the code it runs, its model lane, and no login of the account.

A helper has a shell, and for most event types it reads text people outside the fleet wrote. The account it runs under has ssh keys that
open a shell on other computers, the board's home among them, and the far end cannot tell a helper's connection from a
worker's. So the keys are not there: :func:`boxed` starts the helper's loop under ``bwrap`` with a file system made of
the lists below and nothing else. Not in it: the rest of the account's home (keys, logins, GitHub tokens, the repositories'
mirrors, other runs), ``/run`` (the agent, user manager and docker sockets), other processes, and root through ``sudo``
(bwrap sets no_new_privs). Its one way to the board is its link, whose far end checks the helper's grant
(``kanban_helper_record``).

It has a network of its own with nothing on it. The one way out is the socket :data:`LANE` of the run's directory: a
process outside the box (:func:`lane_argv`, a child of the run's supervisor) carries its connections to one port of this
host's loopback, the relay door the home side named in the start. In the box :func:`open_lane` listens on the same port,
so the model client's address is the one it has everywhere. Bytes are carried as they come: whatever that door answers
without its key, it answers the box too. A network of its own does not cover every kind of socket (``AF_VSOCK`` reaches
the host from there), so a system call filter (:func:`socket_filter`) lets the box make those of :data:`FAMILIES` only.

The run's directory is read by processes outside the box that follow what is in it, so the box can write three files of
it, each mounted by itself: it cannot put a link in their place. Neither can grow past :data:`FILE_MAX`, as no file of
the box can. Everything else it writes is in memory, its run's home too, and goes with it. What it holds in memory and
how many processes it has is limited by a cgroup of its own, which the account's systemd makes (:data:`LIMITS`): a host
where that does not work, or sets no memory limit, starts no box. It can take a lock (``flock``) on a file of the host it
may only read, so an install that wants the same lock waits until the run is over, at most its ten minutes.

``~/.hermes-worker`` is a mount of its own, read-only but for the run's home: its shell could otherwise rename it and put
code in its place that the loop then imports. That home it can write, and the loop reads it: the tool gate inside the box
is a help to an honest helper, and the box is what holds another one.

A host without ``bwrap`` or systemd (macOS) starts no helper that needs the box. In the box no file belongs to root, because its user
namespace knows one user, so the host's tool gate cannot see there that its own files are root's. It is asked outside,
before the box starts (``--box-proof``), and its answer is mounted read-only beside it. The box's own root is read-only
too: its shell could otherwise rename ``/opt`` and put a gate of its own in place. Without that answer nothing starts.
The run's supervisor holds a shared lock on the gate's directory (:func:`hold_gate`): an installer that puts a new gate in
its place leaves the old one until no box has it mounted.
Standard library only, as ``kanban_loop_attach``.
"""
from __future__ import annotations

import contextlib
import os
import platform
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

GATE = "/opt/hermes-gate"   # the host's tool gate, root's; in a box it reads its proof from ``<GATE>.proof``
SYSTEM = ("/usr", "/bin", "/sbin", "/lib", "/lib64", GATE, *(f"/etc/{n}" for n in (
    "alternatives", "bash.bashrc", "ca-certificates", "fonts", "gitconfig", "group", "host.conf", "hosts", "inputrc",
    "ld.so.cache", "ld.so.conf", "ld.so.conf.d", "locale.alias", "localtime", "mime.types", "nsswitch.conf", "passwd",
    "profile", "profile.d", "protocols", "services", "ssl", "terminfo", "timezone")))
#: Under ``~/.hermes-worker``: the code, its interpreter and tools, and the skills.
WORKER = ("hermes-cli", "uv", "bin", "tools", "share", "skills-shared", "git-hooks")
BWRAP, SCOPE = "/usr/bin/bwrap", "/usr/bin/systemd-run"      # the system's own, whatever PATH says
WRITES = ("req", "why", "did")      # of the run's directory
PROOF = "gate"              # of the run's directory: what the gate said of itself
PROOF_SECONDS = 30
FILTER = "filter"           # of the run's directory: what socket_filter() made
FILE_MAX = 64 << 20         # bytes of one file the box writes, of a request and of its store among them
MEMORY_MAX = 4 << 30
LIMITS = (f"MemoryMax={MEMORY_MAX}", "MemorySwapMax=0", "TasksMax=512")      # its files in memory count
FAMILIES = (1, 2, 10)      # AF_UNIX, AF_INET and AF_INET6 by their Linux numbers
#: Machine -> its name in a filter, and the numbers of its calls ``socket`` and ``socketpair``.
_CALLS = {"x86_64": (0xC000003E, 41, 53), "aarch64": (0xC00000B7, 198, 199)}
_IO_URING_SETUP = 425       # a ring makes sockets too, and no filter sees what is asked of one
#: In the box's own cgroup, with the filter as descriptor 9. systemd starts a scope without the limit where the account was
#: not given the memory controller, so it is read back. ``ulimit`` counts blocks of 512 bytes; the two names are systemd's.
_LAUNCH = (f'unset XDG_RUNTIME_DIR INVOCATION_ID; own=$(/usr/bin/sed -n "s/^0:://p" /proc/self/cgroup); '
           f'read -r most <"/sys/fs/cgroup$own/memory.max"; [ "$most" = {MEMORY_MAX} ] || '
           f'{{ echo "loop host: the box has no memory limit here; nothing was started" >&2; exit 1; }}; '
           f'ulimit -f {FILE_MAX // 512} && exec "$@" 9<"$0"')
LANE = "lane"               # of the run's directory: the socket to the model lane
LANE_CALLS = 32             # connections carried at once; more wait
LANE_SECONDS = 10           # for the far side of one to be there
_LANE = "import sys; sys.path.insert(0, sys.argv.pop(1)); from hermes_cli.kanban_helper_box import serve_lane; serve_lane()"


def require() -> str:
    """Path of ``bwrap``; SystemExit on a host that cannot make a box, before anything of the run exists."""
    lacks = [Path(tool).name for tool in (BWRAP, SCOPE) if sys.platform != "linux" or not os.access(tool, os.X_OK)]
    if platform.machine() not in _CALLS:
        lacks.append(f"socket filter for {platform.machine()}")
    if lacks:
        raise SystemExit(f"loop host: no {' and no '.join(lacks)} here, and a card-event helper runs only in a box; nothing was started")
    return BWRAP


def socket_filter() -> bytes:
    """A seccomp program: a socket of no other family than :data:`FAMILIES`, no io_uring, and no call by another
    machine's numbers (32-bit, x32), which would go past the two rules."""
    arch, *calls = _CALLS[platform.machine()]
    load, equal, above, end = 0x20, 0x15, 0x35, 0x06       # BPF_LD|W|ABS, JMP|JEQ|K, JMP|JGE|K, RET|K
    allow, no_family, no_call = 0x7FFF0000, 0x00050000 | 97, 0x00050000 | 38     # EAFNOSUPPORT, ENOSYS on Linux
    # (code, where to go when it holds, when not, operand); a place is a name, None the next line.
    program = [(load, None, None, 4), (equal, None, "no_call", arch),                       # seccomp_data.arch
               (load, None, None, 0), (above, "no_call", None, 0x40000000), (equal, "no_call", None, _IO_URING_SETUP),
               *((equal, "family", None, call) for call in calls), (end, None, None, allow),
               (load, None, None, 16),                                                      # the low half of args[0]
               *((equal, "allow", None, family) for family in FAMILIES),
               (end, None, None, no_family), (end, None, None, no_call), (end, None, None, allow)]
    at = {"family": len(calls) + 6, "no_call": len(program) - 2, "allow": len(program) - 1}
    return b"".join(struct.pack("=HBBI", code, *(at[place] - n - 1 if place else 0 for place in (yes, no)), operand)
                    for n, (code, yes, no, operand) in enumerate(program))


def hold_gate() -> tuple[int, bytes]:
    """``(descriptor, proof)``: the gate's directory under a shared lock, and the gate's own word, asked outside any box,
    that it is the installed one: the device and inode of that same directory. SystemExit for any other answer, a
    failure among them, before anything of the run exists."""
    import fcntl    # here, not at the top: the home side imports this module too, and Windows has none
    gate, said = -1, b""
    try:
        gate = os.open(GATE, os.O_RDONLY | os.O_DIRECTORY)
        fcntl.flock(gate, fcntl.LOCK_SH)
        said = subprocess.run(["/usr/bin/python3", "-I", f"{GATE}/hooks/gate_portable.py", "--box-proof"],
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=PROOF_SECONDS, check=True).stdout
        held = os.fstat(gate)
        if said.strip() == f"{held.st_dev}:{held.st_ino}".encode():
            return gate, said
        why = "its proof does not name the installed directory"
    except (OSError, subprocess.SubprocessError) as exc:
        why = type(exc).__name__
    if gate >= 0:
        os.close(gate)
    raise SystemExit(f"loop host: the tool gate gave no proof for a box ({why}); nothing was started")


def boxed(at: Path, command: list[str]) -> list[str]:
    """``command``, the loop of the run directory ``at``, in its box. ``at`` is the run's final path."""
    home = Path.home()
    worker = home / ".hermes-worker"
    argv = [require(), "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-net", "--die-with-parent", "--seccomp", "9",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", str(home), "--tmpfs", str(worker)]   # no-tmp: ok — the box's own empty one, in memory
    for path in (*SYSTEM, *(str(worker / name) for name in WORKER)):
        argv += ["--ro-bind-try", path, path]
    argv += ["--ro-bind", str(at), str(at), "--perms", "0700", "--tmpfs", str(worker / "runs")]
    for name in WRITES:
        argv += ["--bind", str(at / name), str(at / name)]
    argv += ["--ro-bind", str(at / PROOF), f"{GATE}.proof",
             "--remount-ro", str(worker), "--remount-ro", "/"]      # last: nothing is mounted after them
    account = os.getuid()  # windows-footgun: ok — a box is made on Linux only
    limits = [word for limit in LIMITS for word in ("-p", limit)]
    # Each of these becomes the next one: the supervisor's child stays one process, and bwrap inherits no more than it.
    return ["/usr/bin/env", f"XDG_RUNTIME_DIR=/run/user/{account}", SCOPE, "--user", "--scope", "--quiet", "--collect", *limits,
            "--", "/bin/sh", "-c", _LAUNCH, str(at / FILTER),
            # no-tmp: ok — as above; the login shell's scratch directory is not in the box
            *argv, "--setenv", "TMPDIR", "/tmp", "--chdir", str(home), "--", *command]


# -- the model lane -----------------------------------------------------------------------------------------------

def lane_argv(port: int) -> list[str]:
    """The process that carries the box's connections to this host's ``port``. Started in the run's directory."""
    return [sys.executable, "-P", "-c", _LANE, sys.path[0], str(port)]


def serve_lane() -> None:
    port = int(sys.argv[1])
    server = socket.socket(socket.AF_UNIX)
    server.bind(LANE)       # relative: a socket's path holds 107 characters, and a run's directory may be longer
    server.listen(LANE_CALLS)
    _carry(server, lambda: socket.create_connection(("127.0.0.1", port), LANE_SECONDS))


def open_lane(at: Path, port: int) -> None:
    """In the box: listen on ``port`` and carry each connection to the socket of the run's directory ``at``."""
    directory = os.open(at, os.O_RDONLY | os.O_DIRECTORY)

    def connect() -> socket.socket:
        until = time.monotonic() + LANE_SECONDS
        while True:
            far = socket.socket(socket.AF_UNIX)
            try:
                far.connect(f"/proc/self/fd/{directory}/{LANE}")
                return far
            except OSError:         # the process outside is still starting
                far.close()
                if time.monotonic() > until:
                    raise
                time.sleep(0.05)
    server = socket.create_server(("127.0.0.1", port), backlog=LANE_CALLS)
    threading.Thread(target=_carry, args=(server, connect), daemon=True).start()


def _carry(server: socket.socket, connect: Callable[[], socket.socket]) -> None:
    room = threading.BoundedSemaphore(LANE_CALLS)

    def one(near: socket.socket) -> None:
        try:
            with near, contextlib.suppress(OSError), connect() as far:
                far.settimeout(None)        # a model may think for minutes between two bytes
                back = threading.Thread(target=_copy, args=(far, near), daemon=True)
                back.start()
                _copy(near, far)
                back.join()
        finally:
            room.release()
    while True:
        room.acquire()
        threading.Thread(target=one, args=(server.accept()[0],), daemon=True).start()


def _copy(source: socket.socket, sink: socket.socket) -> None:
    """Until ``source`` ends, or ``sink`` takes no more: then each is told."""
    with contextlib.suppress(OSError):
        while data := source.recv(1 << 16):
            sink.sendall(data)
    for end, how in ((sink, socket.SHUT_WR), (source, socket.SHUT_RD)):
        with contextlib.suppress(OSError):
            end.shutdown(how)
