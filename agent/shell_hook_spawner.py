"""Start hook servers, the completion judge and the pre-PR check at normal priority for a worker that
runs deprioritised (t_132b3fdd, t_c8c14453).

A kanban worker started with ``kanban.worker_cpu_priority: background`` runs at nice 19, with a
utility QoS clamp on macOS and SCHED_IDLE on Linux. All of it is inherited, so the hook servers the
worker starts (``shell_hooks_batch``) ran at the lowest priority too, and on a busy host the safety
hook on every tool call timed out. An unprivileged process cannot lower its own nice (EACCES on both
systems) and macOS has no call that lifts the clamp, so the server must descend from a process that
was never lowered.

That process is this file. The worker launcher (``kanban_proc_bounds``) starts it just BEFORE it
lowers itself and leaves one end of a socketpair open across the exec; ``ENV`` names the owning pid
and the descriptor. The worker sends (argv, env, cwd) plus the pipe ends over the socket and gets the
server's pid back. Only the hook server and the two completion checks (``popen``/``run``) go through
here: the agent and its commands stay lowered.
The spawner exits when the worker's end closes, and each server exits on stdin EOF as before.

Run as a script it is the spawner (stdlib only, ``-I -S``). Imported, it is the worker's side.
"""

import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time

ENV = "HERMES_HOOK_SPAWNER"
# The spawner runs at normal priority, so an answer this late means it is stuck: spawn directly.
_REPLY_TIMEOUT_S = 5.0
# ``run`` returns within its timeout plus this: the wait for a killed process to be reported gone.
KILL_GRACE_S = 5.0
_HEAD = struct.Struct("!I")

_lock = threading.Lock()
_sock = None


def _read_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError
        buf += chunk
    return buf


# --- worker side ---------------------------------------------------------------------------------

def claim():
    """Take the socket the launcher left for THIS process. The pid check makes the variable inert in
    any child that inherited it. Called when ``shell_hooks_batch`` is imported and by ``popen``;
    only the first call finds the variable."""
    global _sock
    with _lock:
        pid, _, fd = os.environ.pop(ENV, "").partition(":")
        if pid != str(os.getpid()):
            return
        try:
            sock = socket.socket(fileno=int(fd))
        except (OSError, ValueError):
            return
        sock.set_inheritable(False)
        sock.settimeout(_REPLY_TIMEOUT_S)
        _sock = sock


class SpawnedProcess:
    """The part of ``subprocess.Popen`` the callers here use, for a process the spawner owns."""

    def __init__(self, pid, stdin, stdout, status):
        self.pid, self.stdin, self.stdout, self.returncode = pid, stdin, stdout, None
        self._status = status  # carries the exit status, then EOF
        self._status_lock = threading.Lock()
        self._reader, self._output = None, b""

    def communicate(self, input=None, timeout=None):
        """``Popen.communicate`` in bytes: after ``TimeoutExpired``, call again to keep waiting."""
        deadline = None if timeout is None else time.monotonic() + timeout

        def left():
            return None if deadline is None else max(0, deadline - time.monotonic())

        def feed():
            try:
                with self.stdin:
                    self.stdin.write(input or b"")
            except OSError:
                pass  # the child closed its stdin early; its exit status tells

        def drain():
            with self.stdout:
                self._output = self.stdout.read()

        if self._reader is None:
            self._reader = threading.Thread(target=drain, daemon=True)
            self._reader.start()
            threading.Thread(target=feed, daemon=True).start()
        self._reader.join(left())
        if self._reader.is_alive():
            raise subprocess.TimeoutExpired("spawned process", timeout)
        self.wait(left())
        return self._output, None

    def wait(self, timeout=None):
        import selectors
        if self.returncode is None:
            with selectors.DefaultSelector() as sel:
                sel.register(self._status, selectors.EVENT_READ)
                if not sel.select(timeout):
                    raise subprocess.TimeoutExpired("spawned process", timeout)
            with self._status_lock:
                if self.returncode is None:
                    status = self._status.read()
                    if not status:
                        # The spawner died, so nobody can say. Make "killed" true before reporting it.
                        import signal
                        try:
                            os.killpg(self.pid, signal.SIGKILL)  # windows-footgun: ok — POSIX only, no spawner on Windows
                        except OSError:
                            pass  # already gone
                    self.returncode = int(status or -9)
        return self.returncode

    def poll(self):
        try:
            return self.wait(timeout=0)
        except subprocess.TimeoutExpired:
            return None

    def kill(self):
        if self.poll() is None:
            import signal
            os.kill(self.pid, signal.SIGKILL)  # windows-footgun: ok — POSIX only, no spawner on Windows


def spawn(argv, env, stderr, cwd=None, timeout=_REPLY_TIMEOUT_S):
    """``argv`` started by the spawner in its own process group, or ``None`` when there is no working
    spawner (the caller starts it directly). A spawner that fails to answer in ``timeout`` seconds is
    not asked again."""
    global _sock
    deadline = time.monotonic() + timeout

    def limit():
        _sock.settimeout(max(0, deadline - time.monotonic()))

    with _lock:
        if _sock is None:
            return None
        body = json.dumps({"argv": argv, "env": env, "cwd": cwd or os.getcwd()}).encode("utf-8", "surrogateescape")
        fds = [*os.pipe(), *os.pipe(), *os.pipe()]
        in_r, in_w, out_r, out_w, status_r, status_w = fds
        pid = 0
        try:
            limit()
            socket.send_fds(_sock, [_HEAD.pack(len(body))], [in_r, out_w, stderr.fileno(), status_w])
            limit()
            _sock.sendall(body)
            limit()
            pid = _HEAD.unpack(_read_exact(_sock, _HEAD.size))[0]
        except (OSError, EOFError):
            _sock.close()
            _sock = None
        finally:
            for fd in (in_r, out_w, status_w) if pid else fds:
                os.close(fd)
        if not pid:
            return None
        return SpawnedProcess(pid, os.fdopen(in_w, "wb"), os.fdopen(out_r, "rb"), os.fdopen(status_r, "rb"))


def popen(argv, stderr, env=None, cwd=None, timeout=None):
    """``argv`` with binary pipes in its own process group, at normal priority when this worker has a
    spawner, else as a plain child. ``TimeoutExpired`` when a stuck spawner used up ``timeout``."""
    start = time.monotonic()
    claim()
    proc = spawn(argv, dict(os.environ if env is None else env), stderr, cwd,
                 _REPLY_TIMEOUT_S if timeout is None else min(_REPLY_TIMEOUT_S, timeout))
    if proc is None:
        if timeout is not None and time.monotonic() - start >= timeout:
            raise subprocess.TimeoutExpired(argv, timeout)
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, env=env,
                                cwd=cwd, start_new_session=os.name == "posix")
    return proc


def run(argv, timeout, env=None):
    """``subprocess.run(argv, capture_output=True, text=True, timeout=...)`` through ``popen``. A timeout
    ends the whole process group. The limit covers the start too: this returns or raises within
    ``timeout`` + ``KILL_GRACE_S``, whatever the spawner does."""
    import tempfile
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryFile() as err:
        proc = popen(argv, err, env, timeout=timeout)
        try:
            out, _ = proc.communicate(b"", max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            if os.name == "posix":
                import signal
                try:
                    os.killpg(proc.pid, signal.SIGKILL)  # windows-footgun: ok — POSIX branch
                except OSError:
                    pass  # already gone (macOS says EPERM for a zombie)
            else:
                proc.kill()
            try:
                proc.wait(KILL_GRACE_S)
            except subprocess.TimeoutExpired:
                pass  # killed, but a stuck spawner cannot confirm it
            raise
        err.seek(0)
        return subprocess.CompletedProcess(argv, proc.returncode, out.decode("utf-8", "replace"),
                                           err.read().decode("utf-8", "replace"))


# --- spawner side --------------------------------------------------------------------------------

def _report_exit(proc, status_w):
    rc = proc.wait()
    try:
        os.write(status_w, b"%d" % rc)
    except OSError:
        pass  # the worker is gone
    os.close(status_w)


def _serve(sock):
    while True:
        head, fds, _, _ = socket.recv_fds(sock, _HEAD.size, 4)
        if not head:
            return
        head += _read_exact(sock, _HEAD.size - len(head))
        req = json.loads(_read_exact(sock, _HEAD.unpack(head)[0]).decode("utf-8", "surrogateescape"))
        stdin, stdout, stderr, status_w = fds
        pid = 0
        try:
            proc = subprocess.Popen(req["argv"], env=req["env"], cwd=req["cwd"], stdin=stdin, stdout=stdout,
                                    stderr=stderr, process_group=0)
            pid = proc.pid
            threading.Thread(target=_report_exit, args=(proc, status_w), daemon=True).start()
        except Exception:
            if not pid:
                os.close(status_w)
        finally:
            for fd in (stdin, stdout, stderr):
                os.close(fd)
        try:
            sock.sendall(_HEAD.pack(pid))
        except OSError:
            # The worker gave up on this launch and may have started its own copy: end this one.
            if pid:
                import signal
                try:
                    os.killpg(pid, signal.SIGKILL)  # windows-footgun: ok — POSIX only, no spawner on Windows
                except OSError:
                    pass
            raise


if __name__ == "__main__":
    try:
        _serve(socket.socket(fileno=int(sys.argv[1])))
    except (EOFError, OSError):
        pass
