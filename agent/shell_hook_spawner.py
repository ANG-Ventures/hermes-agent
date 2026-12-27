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
import select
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
# A process that is gone, with no exit status from the spawner this long after, is reported as -9.
_STATUS_GRACE_S = 2.0
_HEAD = struct.Struct("!I")

_lock = threading.Lock()
_sock = None


def _kill_group(pid):
    import signal
    try:
        os.killpg(pid, signal.SIGKILL)  # windows-footgun: ok — POSIX only, no spawner on Windows
    except OSError:
        pass  # already gone (macOS says EPERM for a zombie)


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
    if ENV not in os.environ:
        return  # no wait behind another thread's launch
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


def keep_for_exec(env):
    """Hand the claimed socket to the program THIS process is about to become with ``env`` (``os.execve``)."""
    with _lock:
        if _sock is not None:
            _sock.set_inheritable(True)
            env[ENV] = f"{os.getpid()}:{_sock.fileno()}"


class SpawnedProcess:
    """The part of ``subprocess.Popen`` the callers here use, for a process the spawner owns. The spawner
    reports the exit status; whether the process still runs is read from the kernel, so a dead or
    stopped spawner can neither hide an exit nor fake one."""

    def __init__(self, pid, process, stdin, stdout, status):
        self.pid, self.stdin, self.stdout, self.returncode = pid, stdin, stdout, None
        self._process = process  # psutil handle (pid + start time), None when it was already gone
        self._status = status  # carries the exit status; EOF without one means the spawner died
        self._lock = threading.Lock()
        self._spawner_lost, self._gone_since = False, None
        self._unsent, self._output = None, bytearray()

    def communicate(self, input=None, timeout=None):
        """``Popen.communicate`` in bytes: after ``TimeoutExpired``, call again to keep waiting. No
        threads, so it also works when the process may not start one."""
        import selectors
        deadline = None if timeout is None else time.monotonic() + timeout

        def left():
            return None if deadline is None else max(0, deadline - time.monotonic())

        if self._unsent is None:
            self._unsent = memoryview(input or b"")
        with selectors.DefaultSelector() as sel:
            if not self._unsent:
                self.stdin.close()
            for pipe, event in ((self.stdin, selectors.EVENT_WRITE), (self.stdout, selectors.EVENT_READ)):
                if not pipe.closed:
                    sel.register(pipe, event)
            while sel.get_map():
                ready = sel.select(left())
                for key, _ in ready:
                    if key.fileobj is self.stdout:
                        chunk = os.read(key.fd, 65536)
                        self._output += chunk
                        done = not chunk
                    else:
                        try:
                            # A ready pipe takes this much without blocking.
                            self._unsent = self._unsent[os.write(key.fd, self._unsent[:select.PIPE_BUF]):]
                        except BrokenPipeError:
                            self._unsent = memoryview(b"")  # it closed its stdin early; its exit status tells
                        done = not self._unsent
                    if done:
                        sel.unregister(key.fileobj)
                        key.fileobj.close()
                if sel.get_map() and left() == 0:
                    raise subprocess.TimeoutExpired("spawned process", timeout)
        self.wait(left())
        return bytes(self._output), None

    def _status_ready(self, timeout):
        import selectors
        with selectors.DefaultSelector() as sel:
            sel.register(self._status, selectors.EVENT_READ)
            return bool(sel.select(timeout))

    def poll(self):
        with self._lock:
            if self.returncode is None and not self._spawner_lost and self._status_ready(0):
                status = os.read(self._status.fileno(), 32)  # one small write: it arrives whole
                if status:
                    self.returncode = int(status)
                else:
                    self._spawner_lost = True
            if self.returncode is None and not _running(self._process):
                now = time.monotonic()
                if self._gone_since is None:
                    self._gone_since = now
                if self._spawner_lost or now - self._gone_since >= _STATUS_GRACE_S:
                    self.returncode = -9  # gone, and nobody can say how it ended
            return self.returncode

    def wait(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        while self.poll() is None:
            step = 0.1 if deadline is None else min(0.1, deadline - time.monotonic())
            if step <= 0:
                raise subprocess.TimeoutExpired("spawned process", timeout)
            if self._spawner_lost:
                time.sleep(min(0.02, step))
            else:
                self._status_ready(step)
        return self.returncode

    def kill(self):
        if self.poll() is None:
            import signal
            try:
                os.kill(self.pid, signal.SIGKILL)  # windows-footgun: ok — POSIX only, no spawner on Windows
            except ProcessLookupError:
                pass


def _identify(pid):
    import psutil
    try:
        return psutil.Process(pid)
    except psutil.NoSuchProcess:
        return None


def _running(process):
    import psutil
    try:
        return process is not None and process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def spawn(argv, env, stderr, cwd=None, timeout=_REPLY_TIMEOUT_S):
    """``argv`` started by the spawner in its own process group, or ``None`` when there is no working
    spawner (the caller starts it directly). ``timeout`` covers the wait for another thread's launch
    too. A spawner that fails to answer in time is not asked again."""
    global _sock
    deadline = time.monotonic() + timeout

    def limit():
        _sock.settimeout(max(0, deadline - time.monotonic()))

    if cwd is None:
        try:
            cwd = os.getcwd()
        except OSError:
            return None  # deleted: only a direct child can inherit it
    if not _lock.acquire(timeout=max(0, timeout)):
        return None
    try:
        if _sock is None or time.monotonic() >= deadline:
            return None
        body = json.dumps({"argv": argv, "env": env, "cwd": cwd}).encode("utf-8", "surrogateescape")
        fds = [*os.pipe(), *os.pipe(), *os.pipe()]
        in_r, in_w, out_r, out_w, status_r, status_w = fds
        pid, process = 0, None
        try:
            limit()
            socket.send_fds(_sock, [_HEAD.pack(len(body))], [in_r, out_w, stderr.fileno(), status_w])
            limit()
            _sock.sendall(body)
            limit()
            pid = _HEAD.unpack(_read_exact(_sock, _HEAD.size))[0]
            if pid:
                process = _identify(pid)
                _sock.sendall(b"\1")  # without this the spawner ends the process again
        except BaseException as exc:  # Ctrl-C too: a half-read answer must not reach the next launch
            _sock.close()
            _sock = None
            if pid:
                _kill_group(pid)
                pid = 0
            if not isinstance(exc, (OSError, EOFError)):
                raise
        finally:
            if not pid:
                for fd in fds:
                    os.close(fd)
        if not pid:
            return None
        try:
            for fd in (in_r, out_w, status_w):
                os.close(fd)
            return SpawnedProcess(pid, process, os.fdopen(in_w, "wb"), os.fdopen(out_r, "rb"),
                                  os.fdopen(status_r, "rb"))
        except BaseException:  # Ctrl-C here: the caller never gets a handle to end the process with
            _kill_group(pid)
            raise
    finally:
        _lock.release()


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
                                # detached-spawn: ok — awaited; its caller kills the group at the timeout
                                cwd=cwd, start_new_session=os.name == "posix")
    return proc


def run(argv, timeout, env=None):
    """``subprocess.run(argv, capture_output=True, text=True, timeout=...)`` through ``popen``. A timeout
    or an interrupt ends the whole process group. The limit covers the start too: this returns or raises
    within ``timeout`` + ``KILL_GRACE_S``, whatever the spawner does."""
    import tempfile
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryFile() as err:
        proc = popen(argv, err, env, timeout=timeout)
        try:
            out, _ = proc.communicate(b"", max(0, deadline - time.monotonic()))
        except BaseException:
            if os.name == "posix":
                _kill_group(proc.pid)
            else:
                proc.kill()
            try:
                proc.wait(KILL_GRACE_S)
            except subprocess.TimeoutExpired:
                pass  # killed, but the kernel has not ended it yet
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
        proc = None
        try:
            proc = subprocess.Popen(req["argv"], env=req["env"], cwd=req["cwd"], stdin=stdin, stdout=stdout,
                                    # detached-spawn: ok — awaited hook server; the worker kills it over SpawnedProcess.kill, and _serve ends with its socket
                                    stderr=stderr, process_group=0)
            threading.Thread(target=_report_exit, args=(proc, status_w), daemon=True).start()
        except Exception:
            if proc is not None:  # no thread to report its exit: the worker starts it directly instead
                _kill_group(proc.pid)
                proc.wait()
                proc = None
            os.close(status_w)
        finally:
            for fd in (stdin, stdout, stderr):
                os.close(fd)
        try:
            sock.sendall(_HEAD.pack(proc.pid if proc else 0))
            taken = proc is None or sock.recv(1)
        except OSError:
            taken = False
        if not taken:
            # The worker gave up on this launch and may have started its own copy: end this one.
            _kill_group(proc.pid)
            return


if __name__ == "__main__":
    try:
        _serve(socket.socket(fileno=int(sys.argv[1])))
    except (EOFError, OSError):
        pass
