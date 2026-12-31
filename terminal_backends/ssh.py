"""SSH remote execution environment with ControlMaster connection persistence."""

import contextlib
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Iterable

from agent import execution
from hermes_constants import socket_safe_tmpdir
from terminal_backends.environment import BaseEnvironment, EnvironmentConnectionError
from terminal_backends.environment_output import _popen_bash
from terminal_backends.file_sync import (
    FileSyncManager, iter_sync_files, quoted_mkdir_command, quoted_rm_command, unique_parent_dirs)
from terminal_backends.remote_common import (
    bash_argv, client_env_with, launch_remote_kill, load_hermes_env_vars, prepend_unset, resolve_passthrough_env,
    run_capture, wait_remote_kills)
from utils.spill_safety import ensure_owned_private_dir

logger = logging.getLogger(__name__)

# Windows OpenSSH has no Unix-socket ControlMaster: ControlPath/ControlMaster options
# fail the connection outright ('getsockname failed: Not a socket'). Skip multiplexing there.
# Skip multiplexing there; each command pays a fresh connection but the backend works. See #73927.
_SSH_MULTIPLEX = os.name != "nt"


def _placed_lease_env_names() -> tuple[str, ...]:
    """Browser-lease names a dispatcher-placed worker forwards into its placed shell (Browser Sandboxes
    pass-3 R1(a)): CDP is driven from the placed shell, so the lease must reach it. A NAMED allowlist
    (``kanban_browser_lease.LEASE_ENV_NAMES``), never ``*``, and only on a placed worker; the
    dispatcher's own credential is not in the list. Values ride SendEnv; the host's sshd must
    ``AcceptEnv`` these names (hermes-home ``fleet/ssh/browser-lease-acceptenv.conf``)."""
    if not os.environ.get("KANBAN_WORKER_PLACEMENT"):
        return ()
    from hermes_cli.kanban_browser_lease import LEASE_ENV_NAMES
    return tuple(n for n in LEASE_ENV_NAMES if os.environ.get(n))


def _placed_kanban_exports() -> str:
    """``export`` line giving a dispatcher-placed worker's remote shell its card identity (t_dad3fadc).
    ssh carries no env and no host AcceptEnv's these names, so on every pool host (kanbanw and owner
    login alike) ``$HERMES_KANBAN_TASK``/``$HERMES_KANBAN_WORKSPACE`` were empty and host scripts that
    key on them (test-gate's card stamp and operator escape, prism-change's worker refusal) saw no card.
    WORKSPACE is the HOST path (the placement's TERMINAL_CWD). The owner marker is not a pid, so a
    ``hermes`` started on the host never resolves itself as the worker (``owns_kanban_worker_authority``
    refuses a non-pid). Not secrets: a card id and a path. None for a delegate_task child."""
    raw, task = os.environ.get("KANBAN_WORKER_PLACEMENT"), execution.current().task_id
    if not raw or not task:
        return ""
    try:
        from agent.delegation_context import KANBAN_OWNER_PID_ENV, is_delegated_child_process_context
        if is_delegated_child_process_context():
            return ""
        workspace = (json.loads(raw).get("env") or {}).get("TERMINAL_CWD") or ""
    except Exception:
        return ""
    values = {"HERMES_KANBAN_TASK": task, KANBAN_OWNER_PID_ENV: f"placed:{os.getpid()}"}
    if workspace:
        values["HERMES_KANBAN_WORKSPACE"] = workspace
    return "export " + " ".join(f"{k}={shlex.quote(v)}" for k, v in sorted(values.items())) + "\n"


# exits 97 unless the forced command fleet-worker-shell set FLEET_WORKER_SESSION=1 (t_3911e84c);
# kept byte-identical to hermes_cli.kanban_worker_pool.WORKER_SESSION_GUARD (a test pins it)
WORKER_SESSION_GUARD = ('[ "${FLEET_WORKER_SESSION:-}" = 1 ] || '
                        '{ echo "not a fleet worker session" >&2; exit 97; }; ')


def control_socket_path(user: str, host: str, port: int, control_scope: str = "", *, probe: str = "",
                        key_path: str = "", control_dir: Path | None = None) -> Path:
    """The plain ControlMaster socket for ``user@host:port`` (+ a kanban run's ``control_scope``). The kanban
    release reads a finished run's footprint over this same master (t_26acfaa2), so both name it here.
    ``key_path`` keys an unscoped socket (t_3911e84c): a master never re-authenticates, so a keyed and an
    unkeyed environment for one user@host:port (a pool-placed delegate child on an owner login) must not
    share one. A scoped socket belongs to one kanban run, whose key is fixed, and keeps its name.
    ``control_dir`` is the directory the environment opened; without it, the shared one it would open."""
    socket_key = f"{user}@{host}:{port}" + (f":{control_scope}" if control_scope else "")
    if key_path and not control_scope:
        socket_key = f"{socket_key}:key:{key_path}"
    if probe:
        socket_key = f"{socket_key}:probe:{probe}"
    if control_dir is None:
        control_dir, private_fallback = _open_control_dir()
        if private_fallback:  # an environment's own, never shared: no master of another process is in it
            shutil.rmtree(control_dir, ignore_errors=True)
    return control_dir / f"{hashlib.sha256(socket_key.encode()).hexdigest()[:16]}.sock"


def control_sockets(plain: Path) -> list[Path]:
    """``plain`` plus every SendEnv-set sibling master beside it (shared 8-char target prefix)."""
    plain = Path(plain)
    siblings = sorted(plain.parent.glob(f"{plain.stem[:8]}*.sock")) if plain.parent.is_dir() else []
    return [plain, *(s for s in siblings if s != plain)]


_RUN_MARK = "hermes-run-"


_RUN_DIR = "$HOME/.hermes-run"


# One file per systemd scope a kanban run's commands ran in: <run scope>/<boot id>_<unit>.scope, holding its cgroup path.
# Beside it <...>.scope.mem: what _MEM_SAMPLER_SH measured there.
SCOPE_REGISTER_DIR = f"{_RUN_DIR}/scopes"


def run_control_scope(run_id: int, task_id: str | None = None) -> str:
    """The control scope of one kanban run. Run ids are per board, card ids are not: with the card in it, two
    boards' runs of the same number share neither an ssh master nor a scope register. It names a directory in
    shell run on the host, and a board import keeps whatever card ids its archive holds: any other id is hashed."""
    if task_id and not re.fullmatch(r"[A-Za-z0-9_-]+", task_id):
        task_id = hashlib.sha256(task_id.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    return f"run{int(run_id)}" + (f"-{task_id}" if task_id else "")


# t_51264630: the memory a scope needed, without what the kernel gives back. memory.peak counts page and inode cache, and
# neither the kernel nor systemd keeps a peak of the rest, so it is read while the commands run: once a second
# anon + shmem + kernel - slab_reclaimable of memory.stat, and, when memory.peak grew since the last look, that peak minus
# the reclaimable part (a spike shorter than a second still counts). $1 = cgroup directory, $2 = the file it appends to:
# "s" at a start, bytes at each new maximum, "e <memory.peak>" at the end. An "s" without its "e" says it was killed.
# One per scope and run (flock). It ends, after a last look, when only sshd and samplers are left in the scope: runs can
# share a scope, and samplers that took each other for work never ended (t_5de799a4). Builtins only.
_MEM_SAMPLER_SH = r"""d=$1 f=$2 m=0 P=0 C=0
while read -r x y; do case $x in s) ;; e) P=$y;; *) (( x > m )) && m=$x;; esac; done < "$f"
echo s >> "$f"
exec 4<> <(:)
v() { x=${s#*$nl$1 }; x=${x%%$nl*}; }
nl=$'\n'
while :; do
  busy= q=(); for g in "$d"{,/loop,/cmds}/cgroup.procs; do [[ ! -e $g ]] || mapfile -t -O ${#q[@]} q < "$g"; done
  for p in "${q[@]}"; do
    [[ $p != $$ ]] && read -r c < "/proc/$p/comm" && [[ $c != sshd* ]] || continue
    a=(); [[ $c != bash ]] || mapfile -d "" -t a < "/proc/$p/cmdline"
    [[ ${#a[@]} == 6 && "${a[0]} ${a[1]} ${a[3]}" == "bash -pc hermes-mem" ]] || { busy=1; break; }
  done
  read -r -d "" s < "$d/memory.stat"; s=$nl$s; read -r p < "$d/memory.peak" || exit
  v slab_reclaimable; r=$x; v anon; n=$x; v shmem; ((n += x)); v kernel; ((n += x - r))
  v active_file; ((r += x)); v inactive_file; ((r += x))
  (( p > P && p - (r > C ? r : C) > n )) && n=$((p - (r > C ? r : C)))
  P=$p C=$r
  (( n > m + m / 128 )) && { m=$n; echo "$m" >> "$f"; }
  [[ $busy ]] || break
  read -rt 1 -u 4
done
echo "e $P" >> "$f"
"""


def _register_scope(control_scope: str) -> str:
    """Shell that notes which systemd scope this command runs in, for the run ``control_scope`` (t_af354475).
    That is the login session of the ssh master it rode, or wherever the worker shell moved it. A run has many:
    a master idle past ControlPersist or dropped by a stalled host is replaced, and the kernel's memory.peak goes
    with its scope. The release reads the run's peak from every scope named here (kanban_headroom). A host without
    scopes (macOS) registers nothing. Then it starts the scope's memory sampler, which does nothing if one runs:
    in its own session, so a kill of the command's process group leaves it, and exec'd, so its argv never holds
    the command's text (a later ``pgrep -f``). hermes-home's ``fleet-worker-shell`` reads the ``_vr_d=`` part too: the
    run's temp folder is named by it."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", control_scope or ""):
        return ""
    return ('{ read -r _vr_c < /proc/self/cgroup && read -r _vr_b < /proc/sys/kernel/random/boot_id && '
            # a loop's connection is split below its scope (terminal_backends.loop_oom_order); the scope holds both parts
            '{ [[ $_vr_c != *.scope/loop ]] || _vr_c=${_vr_c%/loop}; } && '
            # two patterns, not @(a|b): macOS bash 3.2 cannot parse that, and this line precedes every remote command
            f'[[ $_vr_c == 0::/user.slice/*.scope || $_vr_c == 0::/fleetwork.slice/*.scope ]] && _vr_d="{SCOPE_REGISTER_DIR}/{control_scope}" && '
            '_vr_f="$_vr_d/${_vr_b}_${_vr_c##*/}" && '
            '{ [ -s "$_vr_f" ] || (umask 077; mkdir -p "$_vr_d" && echo "${_vr_c#0::}" > "$_vr_f"); } && '
            f'(setsid flock -nF "$_vr_f.mem" bash -pc {shlex.quote(_MEM_SAMPLER_SH)} hermes-mem '
            '"/sys/fs/cgroup${_vr_c#0::}" "$_vr_f.mem" </dev/null >/dev/null 2>&1 &); } 2>/dev/null || :; '
            'unset _vr_b _vr_c _vr_d _vr_f\n')


# A mux client writes its request to the master's unix socket, then passes three descriptors over it.
# macOS gives that socket an 8192-byte buffer: a request that all but fills it (or its last 8192-byte
# part) leaves no room, sendmsg fails "Message too long", and ssh exits 255 before the master opens a
# session. Measured: the last ~60 bytes below every multiple of 8192 (t_3d2e8cc7).
_MUX_BUFFER = 8192
_MUX_MARGIN = 1024  # kept free below each multiple; also covers what ssh adds (TERM, LANG, LC_*, headers)
_MAX_REMOTE_ARG = 128 * 1024  # Linux MAX_ARG_STRLEN: the login shell gets the command as one argument
_MUX_NOT_STARTED = "mux_client_request_session: send fds failed"


def _mux_padding(request_bytes: int, margin: int = _MUX_MARGIN) -> int:
    """Blanks to append so a request of about ``request_bytes`` ends clear of the socket buffer's edge."""
    free = -request_bytes % _MUX_BUFFER
    return free if 0 < free < margin and request_bytes + free < _MAX_REMOTE_ARG else 0


def _run_pidfile(token: str) -> str:
    """Legacy shell path (``$HOME`` expands remotely), in a private 0700 directory."""
    return f"{_RUN_DIR}/{_RUN_MARK}{token}.pid"


def _enter_runtime_dir(variable: str = "XDG_RUNTIME_DIR") -> str:
    """Enter a private tmpfs XDG directory before checking it. Using relative paths after
    checking the cwd keeps a replaced path component from redirecting a pidfile operation.
    Shell builtins check path/owner; one find checks both exact mode and filesystem type.
    The ``(pattern)`` form is load-bearing: the kill command nests this inside ``$( )``, and
    macOS /bin/sh (bash 3.2) reads a bare ``pattern)`` there as the closing paren (syntax error,
    so on a Mac the remote kill never ran and timed-out commands lived on; t_4786c7b1)."""
    return (f'case "${{{variable}:-}}" in (/*) '
            f'CDPATH= cd -P -- "${variable}" && [ -O . ] && '
            '[ "$(PATH=/usr/bin:/bin exec find . -maxdepth 0 -perm 0700 -fstype tmpfs -print)" = . ];; '
            '(*) false;; esac')


def _run_preamble(token: str, runtime_var: str = "XDG_RUNTIME_DIR") -> str:
    """First lines of every remote command: sweep dead pidfiles, then record the ``bash -c`` pid
    (= its process group, as sshd starts each command in its own session) where the kill path can
    find it. A file, not the argv: a top-level ``exec`` replaces the argv but keeps the pid and the
    group. The EXIT trap is best effort (a command that replaces it, ``exec``s or is SIGKILLed
    leaves its file), so the next command on the host removes such leftovers (t_70090b16)."""
    legacy = _run_pidfile(token)
    name = f"{_RUN_MARK}{token}.pid"
    # The off switch affects new writes only: kills and sweeps still see in-flight runtime files.
    enabled = "false" if os.getenv("HERMES_SSH_RUNTIME_PIDFILES") == "0" else (
        '[ "${HERMES_SSH_RUNTIME_PIDFILES:-}" != 0 ]')
    return (f": {_RUN_MARK}{token}\n"
            f"{_stale_pidfile_sweep()}\n"
            f"if ({{ {_enter_runtime_dir(runtime_var)}; }} || exit 1;\n"
            f"{_stale_pidfile_sweep('.')};\n"
            f"{enabled} || exit 1; umask 077;\n"
            f"echo $$ >| '{name}' || {{ rm -f -- '{name}'; exit 1; }}) 2>/dev/null; then\n"
            f'printf -v _vr_dir %q "${runtime_var}"\n'
            # Only unlink on exit, never read or write a PID. Quote/freeze the original path.
            f'''trap "CDPATH= cd -P -- $_vr_dir && [ -O . ] && rm -f -- '{name}'" EXIT\n'''
            "unset _vr_dir\n"
            "else\n"
            f'''(umask 077; mkdir -p "{_RUN_DIR}" && echo $$ >| "{legacy}") 2>/dev/null;\n'''
            f'''trap "rm -f \\"{legacy}\\"" EXIT\n'''
            "fi\n")


def _stale_pidfile_sweep(directory: str = _RUN_DIR) -> str:
    """Shell that removes this writer's pidfiles (``hermes-run-<32 hex>.pid`` only) whose pid is
    gone. Builtins only (no fork unless a file is removed); an empty or non-numeric file (pid not
    written yet) is kept; its loop variables are unset so the command never sees them."""
    name = _RUN_MARK + "[0-9a-f]" * 32 + ".pid"
    return (f"for _vr_f in \"{directory}\"/{name}; do "
            "[ -f \"$_vr_f\" ] || continue; _vr_p=; read -r _vr_p < \"$_vr_f\" 2>/dev/null; "
            "case \"$_vr_p\" in ''|*[!0-9]*) continue;; esac; "
            "kill -0 \"$_vr_p\" 2>/dev/null || rm -f -- \"$_vr_f\"; done 2>/dev/null; unset _vr_f _vr_p")


_KILLED_MARK = "hermes-run-killed"


def _remote_group_kill_command(token: str, *, grace: bool = True, await_start: bool = False) -> str:
    """Remote ``sh`` that signals the process group of the command that wrote ``token``'s pidfile
    (TERM, 1 s, KILL; KILL only without ``grace``), so ``cmd &`` children die too. A pid that is
    not its own group leader is signalled alone. No pidfile (the command already exited) = no-op.
    Prints ``_KILLED_MARK`` once a signal reached a live process. ``await_start`` looks for the pidfile
    for up to 2 s: a command killed as it starts may not have written it yet."""
    sigs = "TERM KILL" if grace else "KILL"
    f = _run_pidfile(token)
    name = f"{_RUN_MARK}{token}.pid"
    find = (
        f'''if [ -f "{f}" ]; then p=$(cat "{f}" 2>/dev/null); rm -f "{f}"; '''
        f'''else p=$({{ {_enter_runtime_dir()}; }} && [ -f './{name}' ] && '''
        f'''{{ cat './{name}'; rm -f -- './{name}'; }}) 2>/dev/null; fi; ''')
    if await_start:
        find += f'''n=0; while [ -z "$p" ] && [ $n -lt 20 ]; do sleep 0.1; n=$((n+1)); {find}done; '''
    script = (
        find +
        "case \"$p\" in ''|*[!0-9]*) exit 0;; esac; "
        "g=$(ps -o pgid= -p \"$p\" | tr -d ' '); [ -n \"$g\" ] || exit 0; "
        "[ \"$g\" = \"$p\" ] && t=\"-$g\" || t=\"$p\"; "
        f"for sig in {sigs}; do kill -s $sig -- \"$t\" 2>/dev/null || exit 0; echo {_KILLED_MARK}; "
        "[ $sig = TERM ] && sleep 1; done; exit 0")
    return "sh -c " + shlex.quote(script)


# Remote half of a plain ``ssh host cmd`` timeout (t_4786c7b1). Killing the local client never reaches
# the remote command: without a pty sshd sends it no SIGHUP, and under a ControlMaster the sshd that
# owns it stays up. So the remote side keeps its own clock and, if the command still runs after
# ``$1`` s, sends SIGHUP to its process group (sshd gives every command its own session), which is
# what a terminal hangup does: nohup'd jobs ignore it, setsid / detached-run.py jobs are in another
# group. POSIX sh + ps only: macOS has no setsid(1) and dash has no job control without a tty.
# KILL for the watchdog's sleep, never TERM: a TERM sent between dash's fork and the exec of sleep is lost, and
# ``$!`` rather than a variable set after the fork, which the trap could still find empty. Either left a sleep of
# ``$1`` s behind a command that ended at once.
_DEADLINE_SH = (
    't=$1 c=$2; g=$(ps -o pgid= -p $$ | tr -d " "); '
    '(trap "kill -9 \\$! 2>/dev/null; exit 0" TERM; sleep "$t" & wait $! && [ -n "$g" ] && kill -HUP -"$g") '
    '</dev/null >/dev/null 2>&1 & w=$!; '
    '"${SHELL:-/bin/sh}" -c "$c"; s=$?; kill $w 2>/dev/null; exit $s')


def remote_deadline_command(command: str, timeout: float) -> str:
    """The remote half of ``ssh host <this>`` for a caller that kills ssh after ``timeout`` s: runs
    ``command`` in the remote login shell, as plain ``ssh host command`` does, and hangs it up on the
    remote side once ``timeout`` s pass. Single quotes always (zsh expands a bare leading ``=``).
    A timeout that is not a positive finite number sets no deadline (``sleep 0`` would hang the
    command up as it starts): ``command`` is returned unchanged."""
    if not (isinstance(timeout, (int, float)) and 0 < timeout < float("inf")):
        return command
    secs = format(float(timeout), "f").rstrip("0").rstrip(".")  # no exponent: sleep(1) on macOS rejects 1e+06
    if secs == "0":  # below 1 us: formats to sleep 0
        return command
    def sq(s: str) -> str:
        return "'" + s.replace("'", "'\"'\"'") + "'"
    return f"sh -c {sq(_DEADLINE_SH)} sh {secs} {sq(command)}"


def _ensure_ssh_available() -> None:
    """Fail fast with a clear error when the SSH client is unavailable."""
    for tool in ("ssh", "scp"):
        if not shutil.which(tool):
            raise RuntimeError(f"{tool.upper()} is not installed or not in PATH. "
                               "Install OpenSSH client: apt install openssh-client")


def _sync_error(reason: str, subject: str, what: str = "the SSH connection") -> EnvironmentConnectionError:
    return EnvironmentConnectionError(
        reason, retry_hint=f"{subject} failed — verify {what} is healthy, then retry.")


# A control dir must leave room for ``/<16 hex>.sock`` plus the 17-byte suffix OpenSSH appends to
# its temporary ControlMaster listener, inside macOS's 103 usable ``sun_path`` bytes (Linux: 107).
_CONTROL_DIR_MAX_BYTES = 103 - len("/0123456789abcdef.sock") - 17
_SHORT_TMP_ROOT = "/tmp"  # no-tmp: ok — AF_UNIX sun_path budget; every dir under it is ownership-checked


def _is_private_runtime_dir(path: str) -> bool:
    """``$XDG_RUNTIME_DIR`` as the spec promises it (a real dir we own, no group/other access), the same
    test the gateway's control socket applies: an inherited or mis-set value naming a shared dir must
    not host a ``hermes-ssh`` leaf another user could create first."""
    try:
        # Path drops trailing / and /. before lstat (which would otherwise follow a symlink),
        # while retaining .. components so lstat checks the actual traversed directory.
        st = Path(path).lstat()
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077  # windows-footgun: ok — POSIX only (_SSH_MULTIPLEX)


def _open_control_dir() -> tuple[Path, bool]:
    """Per-user ControlMaster socket dir that fits ``sun_path`` (#133436) and is proven ours (#80284).

    Candidates, best first: ``$XDG_RUNTIME_DIR`` (per-user 0700), then a per-uid name under the
    socket-safe temp root and under ``/tmp`` (a deep profile scratch TMPDIR does not fit). Those
    names are predictable and the roots may be shared, so a candidate that is not a real directory
    we own (pre-created by another user, or a planted symlink) is refused rather than adopted;
    when every one is squatted, a fresh ``mkdtemp`` dir keeps the backend up. The flag is True
    only for that fallback: it belongs to this instance alone and goes when the instance does."""
    if not _SSH_MULTIPLEX:  # no Unix-socket ControlMaster; %TEMP% is per-user
        return Path(ensure_owned_private_dir(Path(tempfile.gettempdir()) / "hermes-ssh")), False
    per_user = f"hermes-ssh-{os.getuid()}"  # windows-footgun: ok — POSIX only (_SSH_MULTIPLEX)
    roots = list(dict.fromkeys(r for r in (socket_safe_tmpdir(), _SHORT_TMP_ROOT) if os.path.isdir(r)))
    candidates = [Path(root) / per_user for root in roots]
    xdg = os.environ.get("XDG_RUNTIME_DIR", "")
    if os.path.isabs(xdg) and _is_private_runtime_dir(xdg):
        candidates.insert(0, Path(xdg) / "hermes-ssh")
    for candidate in candidates:
        if len(os.fsencode(candidate)) > _CONTROL_DIR_MAX_BYTES:
            continue
        try:
            return Path(ensure_owned_private_dir(candidate)), False
        except OSError as exc:
            logger.warning("SSH: not using control-socket dir %s: %s", candidate, exc)
    return Path(tempfile.mkdtemp(prefix="hssh-", dir=min(roots, key=len))), True


_CONTROL_SOCKET_LOCK = threading.Lock()
_CONTROL_SOCKET_REFS: dict[str, int] = {}


def _acquire_control_socket_ref(socket_path: Path) -> None:
    key = str(socket_path)
    with _CONTROL_SOCKET_LOCK:
        _CONTROL_SOCKET_REFS[key] = _CONTROL_SOCKET_REFS.get(key, 0) + 1


def _release_control_socket_ref(socket_path: Path) -> bool:
    """Decrement refcount for *socket_path*; return True when the last holder released it."""
    key = str(socket_path)
    with _CONTROL_SOCKET_LOCK:
        remaining = _CONTROL_SOCKET_REFS.get(key, 0) - 1
        if remaining > 0:
            _CONTROL_SOCKET_REFS[key] = remaining
            return False
        _CONTROL_SOCKET_REFS.pop(key, None)
        return True


class SSHEnvironment(BaseEnvironment):
    """Run commands on a remote machine over SSH.

    Spawn-per-call: every execute() spawns a fresh ``ssh ... bash -c`` process.
    Session snapshot preserves exported env vars across calls (unless
    ``persistent=False``); CWD persists via in-band
    stdout markers. Uses SSH ControlMaster for connection reuse.
    """

    # Passthrough values are re-forwarded on every command (see _run_bash), so like docker/local
    # they stay out of the remote snapshot under multiplex.
    _profile_scoped_passthrough = True
    _passwordless_sudo_probe_supported = True
    # Class-level defaults: an instance may be built without __init__ (test doubles).
    control_scope = ""
    log_file = ""
    key_path = ""
    # cleanup() only closes the ControlMaster sockets: a nohup'd background job keeps running on
    # the host and the next execute() reconnects, so its poller still collects the real exit.
    cleanup_stops_processes = False
    _mux_margin = _MUX_MARGIN

    def __init__(self, host: str, user: str, cwd: str = "~",
                 timeout: int = 60, port: int = 22, key_path: str = "",
                 probe_only: bool = False, sync_files: bool = True,
                 control_scope: str = "", log_file: str = "", persistent: bool = True,
                 passthrough_env: bool = True):
        from terminal_backends.config import coerce_ssh_remote_cwd

        # cwd may be a raw terminal.cwd naming a directory on the machine running Hermes; coercion is
        # idempotent, so callers that already coerced are unaffected.
        super().__init__(cwd=coerce_ssh_remote_cwd(cwd, "ssh"), timeout=timeout, persist_env=persistent)
        self._passthrough_env = passthrough_env
        if not passthrough_env:
            self._profile_scoped_passthrough = False
        self.host, self.user, self.port, self.key_path = host, user, port, key_path
        self.log_file = log_file
        self.control_scope = control_scope
        self.control_dir, self._owns_control_dir = _open_control_dir()
        # Short, deterministic socket name: the path must stay under macOS's 104-byte sun_path
        # limit (raw user@host:port + SSH's 16-byte suffix under a deep $TMPDIR exceeds it), and
        # stability across reconnects keeps ControlMaster reuse working. A probe gets its own
        # per-instance socket so its cleanup() can never close the agent's shared master.
        # ``control_scope`` (a kanban run) gives concurrent processes to one target their own
        # master instead of racing to create the shared one.
        self.control_socket = control_socket_path(
            user, host, port, control_scope, probe=self._session_id if probe_only else "", key_path=key_path,
            control_dir=self.control_dir)
        _acquire_control_socket_ref(self.control_socket)
        self._socket_ref_held = True
        self._sync_manager = None  # cleanup() reads it; set before anything below can raise
        self._pending_remote_kills: list[subprocess.Popen] = []  # cleanup() lets these land first
        try:
            _ensure_ssh_available()
            self._establish_connection()
        except BaseException:
            if self._socket_ref_held:
                self._socket_ref_held = False
                _release_control_socket_ref(self.control_socket)
            if self._owns_control_dir:  # no instance survives to clean up this private fallback
                shutil.rmtree(self.control_dir, ignore_errors=True)
            raise
        if probe_only:
            return
        self._remote_home_detected = False
        self._remote_home = self._detect_remote_home()
        if sync_files:
            self._ensure_remote_dirs()
            self._sync_manager = FileSyncManager(
                get_files_fn=lambda: iter_sync_files(f"{self._remote_home}/.hermes"),
                upload_fn=self._scp_upload, delete_fn=self._ssh_delete,
                bulk_upload_fn=self._ssh_bulk_upload, bulk_download_fn=self._ssh_bulk_download)
            self._sync_manager.sync(force=True)
        self.init_session()

    def _control_socket_for(self, send_env: tuple[str, ...]) -> Path:
        """One ControlMaster per SendEnv name-set, beside the plain target socket: a mux master only
        relays the env names it was itself started with and silently drops the rest, so a passthrough
        command must ride a master that knows its names. scp/sync/probes keep the plain socket."""
        plain = Path(self.control_socket)
        if not send_env:
            return plain
        # <target-id[:8]><names-hash[:8]>.sock: same length as the plain socket (macOS's 104-byte
        # sun_path cap) and prefix-globbable so cleanup() finds every sibling without extra state.
        digest = hashlib.sha256(" ".join(send_env).encode()).hexdigest()[:8]
        return plain.with_name(f"{plain.stem[:8]}{digest}.sock")

    def _control_sockets(self) -> list[Path]:
        """The plain socket plus every SendEnv-set sibling (shared 8-char target prefix)."""
        return control_sockets(self.control_socket)

    @property
    def _target(self) -> str:
        """``user@host`` when a login user is set, else ``host`` (lets ``~/.ssh/config`` supply ``User``)."""
        return f"{self.user}@{self.host}" if self.user else self.host

    def _target_flags(self, port_flag: str) -> list:
        """Port/key flags shared by ssh (``-p``) and scp (``-P``)."""
        flags = [port_flag, str(self.port)] if self.port != 22 else []
        # IdentitiesOnly: with a key named, offer only it, never the agent's or the default keys
        # (a pool owner login accepts the owner's own key too, past the worker wrapper). An unreadable
        # key turns auth off: ssh would fall back to the ssh_config IdentityFile, the owner's key (t_3911e84c).
        if not self.key_path:
            return flags
        # expanded once, here: os.access() reads a literal "~/..." as missing (a04c57100fc5)
        key = os.path.expanduser(self.key_path)
        # IdentityAgent=none: no agent key (the owner's, if loaded) is ever offered (fb4485599af6)
        flags += ["-i", key, "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none"]
        if not os.access(key, os.R_OK):
            flags += ["-o", "PubkeyAuthentication=no", "-o", "PasswordAuthentication=no",
                      "-o", "KbdInteractiveAuthentication=no"]
        return flags

    def _build_ssh_command(self, extra_args: list | None = None, send_env: Iterable[str] = (),
                           log_file: str = "") -> list:
        send_env = tuple(sorted(send_env))
        cmd = ["ssh"]
        if log_file:
            # The command path merges stderr into the tool result: ssh's own diagnostics
            # ("ControlSocket ... already exists") go to the log; the remote command's stderr stays.
            cmd.extend(["-E", log_file])
        if _SSH_MULTIPLEX:
            cmd.extend(["-o", f"ControlPath={self._control_socket_for(send_env)}",
                        "-o", "ControlMaster=auto", "-o", "ControlPersist=300"])
        cmd.extend(["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=10"])
        # A peer that stops answering (NAT/firewall idle expiry, a suspended host) sends no RST/FIN:
        # without keepalives the call hangs until the tool timeout, and the probes also keep NAT
        # mappings from idling out. sshd answers these, not the command, so a silent command stays up.
        # Only the process that owns the TCP connection uses them: the ControlMaster, which inherits
        # this argv from the first command that starts it (a mux client's own value is ignored).
        cmd.extend(["-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2"])
        # Names only; values ride the ssh client's own environment (never the remote command text).
        cmd.extend(arg for name in send_env for arg in ("-o", f"SendEnv={name}"))
        cmd.extend(self._target_flags("-p"))
        cmd.extend(extra_args or [])
        cmd.extend(["--", self._target])
        return cmd

    def _guarded(self, remote_cmd: str) -> str:
        """``remote_cmd`` behind the worker-session guard when a worker key is pinned (t_3911e84c
        fb4485599af6): ssh may still log in with the ssh_config IdentityFile, the owner's key, past the
        forced command that exports FLEET_WORKER_SESSION=1. Same text as kanban_worker_pool's guard."""
        return WORKER_SESSION_GUARD + remote_cmd if self.key_path else remote_cmd

    def _run_ssh(self, remote_cmd: str, timeout: float) -> subprocess.CompletedProcess:
        """Run one remote shell command over the multiplexed connection, capturing output."""
        return run_capture(self._build_ssh_command() + [self._guarded(remote_cmd)], timeout=timeout)

    def _run_ssh_checked(self, remote_cmd: str, timeout: float, reason: str, subject: str) -> None:
        result = self._run_ssh(remote_cmd, timeout=timeout)
        if result.returncode != 0:
            raise _sync_error(f"{reason}: {result.stderr.strip()}", subject)

    def _establish_connection(self):
        try:
            result = self._run_ssh("echo 'SSH connection established'", timeout=15)
        except subprocess.TimeoutExpired:
            raise EnvironmentConnectionError(
                f"SSH connection to {self._target} timed out",
                retry_hint=(f"Check that {self.host} is up and reachable on port {self.port} "
                            "and that sshd is running, then retry."))
        if result.returncode != 0:
            error_msg = result.stderr.strip() or result.stdout.strip()
            raise EnvironmentConnectionError(
                f"SSH connection failed: {error_msg}",
                retry_hint=(f"Check that {self.host} is up, sshd is running on port {self.port}, and "
                            f"{self.user or 'your SSH user'} can log in with the configured key, then retry — "
                            "the connection is re-established automatically."))

    def _detect_remote_home(self) -> str:
        """Detect the remote user's home directory."""
        with contextlib.suppress(Exception):
            result = self._run_ssh("echo $HOME", timeout=10)
            if result.returncode == 0 and result.stdout.strip():
                logger.debug("SSH: remote home = %s", result.stdout.strip())
                self._remote_home_detected = True
                return result.stdout.strip()
        if self.user == "root":
            return "/root"
        return f"/home/{self.user}" if self.user else "~"

    def _ensure_remote_dirs(self) -> None:
        """Create base ~/.hermes directory tree on remote in one SSH call."""
        base = f"{self._remote_home}/.hermes"
        self._run_ssh(quoted_mkdir_command([base, f"{base}/skills", f"{base}/credentials", f"{base}/cache"]),
                      timeout=10)

    def _scp_upload(self, host_path: str, remote_path: str) -> None:
        """Upload a single file via scp over ControlMaster."""
        self._run_ssh(f"mkdir -p {shlex.quote(str(Path(remote_path).parent))}", timeout=10)
        scp_cmd = ["scp"] + (["-o", f"ControlPath={self.control_socket}"] if _SSH_MULTIPLEX else [])
        scp_cmd += self._target_flags("-P") + [host_path, f"{self._target}:{remote_path}"]
        result = run_capture(scp_cmd, timeout=30)
        if result.returncode != 0:
            raise _sync_error(f"scp failed: {result.stderr.strip()}", f"File sync to {self._target}")

    def _ssh_bulk_upload(self, files: list[tuple[str, str]]) -> None:
        """Upload many files in one tar-over-SSH stream: local ``tar c`` piped through one SSH
        connection to remote ``tar x``, after a single batched ``mkdir -p``."""
        if not files:
            return
        base = f"{self._remote_home}/.hermes"
        parents = unique_parent_dirs(files)
        if parents:
            # Directory list goes over stdin, not argv: a real skills tree
            # (thousands of dirs) overflows the remote shell's single-argument
            # limit ("/bin/bash: Argument list too long") and the whole sync
            # then fails and retries on every tool call. (Not run_capture: that
            # closes stdin.)
            result = subprocess.run(
                self._build_ssh_command() + [self._guarded("xargs -0 mkdir -p --")],
                input="\0".join(parents) + "\0", capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=30, check=False)
            if result.returncode != 0:
                raise _sync_error(f"remote mkdir failed: {result.stderr.strip()}",
                                  f"Remote directory setup on {self.host}")

        # Symlink staging avoids fragile GNU tar --transform rules. On Windows
        # without Developer Mode symlink creation raises OSError winerror 1314;
        # only that case falls back to a plain copy, other OSErrors re-raise.
        with tempfile.TemporaryDirectory(prefix="hermes-ssh-bulk-") as staging:
            for host_path, remote_path in files:
                try:
                    rel_remote = os.path.relpath(remote_path, base)
                except ValueError as exc:
                    raise RuntimeError(f"remote path {remote_path!r} is not under sync base {base!r}") from exc
                if rel_remote == "." or rel_remote.startswith("../"):
                    raise RuntimeError(f"remote path {remote_path!r} escapes sync base {base!r}")
                staged = os.path.join(staging, rel_remote)
                os.makedirs(os.path.dirname(staged), exist_ok=True)
                try:
                    os.symlink(os.path.abspath(host_path), staged)
                except OSError as e:
                    if getattr(e, "winerror", None) != 1314:
                        raise
                    shutil.copy2(host_path, staged)

            # --no-overwrite-dir keeps tar from stamping the staging dir's mode onto
            # existing dirs (e.g. /home/<user>); a umask-002 0775 home breaks sshd StrictModes.
            ssh_cmd = self._build_ssh_command() + [
                self._guarded(f"tar xf - --no-overwrite-dir -C {shlex.quote(base)}")]
            tar_proc = subprocess.Popen(["tar", "-chf", "-", "-C", staging, "."], stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                ssh_proc = subprocess.Popen(ssh_cmd, stdin=tar_proc.stdout,
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except Exception:
                tar_proc.kill()
                tar_proc.wait()
                raise
            tar_proc.stdout.close()  # let tar_proc receive SIGPIPE if ssh_proc exits early
            try:
                _, ssh_stderr = ssh_proc.communicate(timeout=120)
                # communicate() (not wait()) drains stderr so tar can't deadlock on >PIPE_BUF errors.
                if tar_proc.poll() is None:
                    _, tar_stderr_raw = tar_proc.communicate(timeout=10)
                else:
                    tar_stderr_raw = tar_proc.stderr.read() if tar_proc.stderr else b""
            except subprocess.TimeoutExpired:
                for proc in (tar_proc, ssh_proc):
                    proc.kill()
                for proc in (tar_proc, ssh_proc):
                    proc.wait()  # kill both first, then reap: never wait on one while the other blocks
                raise EnvironmentConnectionError(
                    "SSH bulk upload timed out",
                    retry_hint=f"Bulk file sync to {self.host} timed out — check the connection and retry.")
            if tar_proc.returncode != 0:
                raise RuntimeError(f"tar create failed (rc={tar_proc.returncode}): "
                                   f"{tar_stderr_raw.decode(errors='replace').strip()}")
            if ssh_proc.returncode != 0:
                raise _sync_error(f"tar extract over SSH failed (rc={ssh_proc.returncode}): "
                                  f"{ssh_stderr.decode(errors='replace').strip()}",
                                  f"File sync over SSH to {self.host}", what="the connection")
        logger.debug("SSH: bulk-uploaded %d file(s) via tar pipe", len(files))

    def _ssh_bulk_download(self, dest: Path) -> None:
        """Download remote .hermes/ as a tar archive."""
        # Tar from / with the full path so archive entries keep absolute paths
        # (home/user/.hermes/skills/f.py), matching _pushed_hashes keys.
        rel_base = f"{self._remote_home}/.hermes".lstrip("/")
        # Live sockets inside .hermes (gateway.sock and friends) cannot be archived: tar prints
        # "socket ignored" and some builds exit 2, which failed every sync-back and left a
        # multi-GB temp tar behind on each retry. Exclude them up front.
        ssh_cmd = self._build_ssh_command() + [
            self._guarded(f"tar cf - --exclude='*.sock' -C / {shlex.quote(rel_base)}")]
        with open(dest, "wb") as f:
            result = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.PIPE, timeout=120, check=False)
        if result.returncode != 0:
            stderr = result.stderr.decode(errors="replace").strip()
            # A socket not named *.sock is the only rc=2 we knowingly accept, and only when
            # nothing else was reported — anchored to the diagnostic suffix so a filename merely
            # containing "socket ignored" cannot sneak through. Every other status still fails.
            diagnostic_lines = [line for line in stderr.splitlines() if line.strip()]
            tolerated = result.returncode == 2 and bool(diagnostic_lines) and all(
                line.endswith(": socket ignored") for line in diagnostic_lines)
            if not tolerated:
                raise _sync_error(f"SSH bulk download failed: {stderr}",
                                  f"File sync from {self.host}")

    def _ssh_delete(self, remote_paths: list[str]) -> None:
        self._run_ssh_checked(quoted_rm_command(remote_paths), 10, "remote rm failed",
                              f"Remote file cleanup on {self.host}")

    def _before_execute(self) -> None:
        if self._sync_manager is not None:
            self._sync_manager.sync()  # rate-limited internally

    def _run_bash(self, cmd_string: str, *, login: bool = False, timeout: int = 120,
                  stdin_data: str | None = None) -> subprocess.Popen:
        """Forward the passthrough allowlist (skill ``required_environment_variables`` +
        ``terminal.env_passthrough``) the way docker does: ``SendEnv`` carries the names, the ssh
        client's env carries the values, so secrets never enter the remote ``bash -c`` argv. The
        remote sshd must ``AcceptEnv`` them (#14091). Profile-scoped names missing from the active
        scope are unset remotely so a shared host cannot serve another profile's value."""
        values, unset_names = (
            resolve_passthrough_env(explicit_forward=_placed_lease_env_names(), hermes_env_loader=load_hermes_env_vars)
            if getattr(self, "_passthrough_env", True) else ({}, set())
        )
        token = uuid.uuid4().hex
        # Capture XDG from the SSH login shell, the same context used by the kill command.
        # Bash startup (including login profiles and BASH_ENV) may set a different value.
        remote = ('_vr_runtime=$1; shift\n' + _run_preamble(token, "_vr_runtime")
                  + 'unset _vr_runtime\n' + _register_scope(self.control_scope) + self._guarded(_placed_kanban_exports()
                                                         + prepend_unset(cmd_string, unset_names)))
        # Read XDG in POSIX sh, not the user's login shell or Bash startup files.
        # exec keeps the original SSH process group and the final argv is still the Bash script.
        dispatch = 'exec bash "$@" bash "${XDG_RUNTIME_DIR:-}"'
        remote_argv = ["exec", "sh", "-c", shlex.quote(dispatch), "sh", *bash_argv(shlex.quote(remote), login)[1:]]
        # A client of a live master logs to its own file, so "never started" is read from this command's
        # ssh and no sibling's. Whoever starts a master keeps the run log: the master writes there for life.
        call_log = None
        if _SSH_MULTIPLEX:
            request = " ".join(remote_argv) + "".join(f"{k}={v}    " for k, v in values.items())
            if pad := _mux_padding(len(request.encode("utf-8", "surrogateescape")), self._mux_margin):
                remote_argv.append(" " * (pad - 1))  # ssh joins with a blank; the login shell drops them
            if self._control_socket_for(tuple(sorted(values))).exists():
                call_log = self.control_dir / f"{token}.log"
        cmd = self._build_ssh_command(send_env=values, log_file=str(call_log or self.log_file)) + remote_argv
        client_env = client_env_with(values)
        proc = _popen_bash(cmd, stdin_data, env=client_env) if client_env is not None else _popen_bash(cmd, stdin_data)
        proc._hermes_run_token, proc._hermes_ssh_log = token, call_log
        return proc

    def _take_ssh_log(self, proc) -> str:
        """What this command's own ssh client logged, moved to the run log."""
        path = getattr(proc, "_hermes_ssh_log", None)
        if not isinstance(path, Path):
            return ""
        text = ""
        with contextlib.suppress(OSError):
            text = path.read_text(encoding="utf-8-sig", errors="replace")
            path.unlink()
        if text and self.log_file:
            with contextlib.suppress(OSError), open(self.log_file, "a", encoding="utf-8") as f:
                f.write(text)
        return text

    def execute(self, command: str, cwd: str = "", **kwargs) -> dict:
        """Retry once a command that ssh never handed to its master: it did not run, so this cannot run it
        twice. A second failure says so in the output (t_3d2e8cc7)."""
        result = super().execute(command, cwd, **kwargs)
        if result.pop("ssh_not_started", False):
            self._mux_margin = 2 * _MUX_MARGIN  # ssh added more than expected: give the retry another length
            recreated = result.get("environment_recreated")
            result = super().execute(command, cwd, **kwargs)
            if result.pop("ssh_not_started", False):
                logger.warning("SSH: command not started on %s@%s, twice", self.user, self.host)
                result["output"] += "\n[tried twice]"
            if recreated:
                result["environment_recreated"] = True
        return result

    def _kill_process(self, proc):
        """Kill the REMOTE command's process group over a separate ssh (the ControlMaster when one is
        up), then the local client. Killing only the client leaves the remote ``bash -c`` tree running:
        without a pty sshd sends it no signal, so a silent ``grep -r`` ran on for 30+ h after its tool
        call timed out (t_44017fbc). Never waits for the round trip (``launch_remote_kill``)."""
        self._launch_remote_group_kill(proc, grace=True)
        super()._kill_process(proc)

    def _force_kill_process(self, proc):
        """Hard-exit path: KILL only. The kill's ssh runs in its own session, so it finishes after
        this process exits."""
        self._launch_remote_group_kill(proc, grace=False)
        super()._kill_process(proc)

    def _launch_remote_group_kill(self, proc, *, grace: bool) -> None:
        token = getattr(proc, "_hermes_run_token", None)
        if not token:
            return
        command = _remote_group_kill_command(token, grace=grace, await_start=True)
        killer = launch_remote_kill(self._build_ssh_command() + [self._guarded(command)], label="ssh-remote-kill")
        if killer is not None:
            self._pending_remote_kills = [*(p for p in self._pending_remote_kills if p.poll() is None), killer]

    def _remote_group_kill(self, token: str, *, grace: bool) -> bool | None:
        """True: a live remote command was signalled; False: none was running; None: unknown."""
        try:
            result = self._run_ssh(_remote_group_kill_command(token, grace=grace), timeout=5)
        except Exception:
            logger.debug("SSH: remote process-group kill failed", exc_info=True)
            return None
        if getattr(result, "returncode", 0) != 0:
            return None
        return _KILLED_MARK in (getattr(result, "stdout", "") or "")

    def _wait_for_process(self, proc, timeout: int = 120, **kwargs) -> dict:
        """An ssh client that exits 255 without the command's cwd marker may have lost its
        connection (master ended, host gone) while the remote command still runs; sshd sends a
        tty-less command no signal, so it would run on unowned (t_db3261ec). Kill its group and say
        so. With nothing left running the result says it was the command's own 255 or a dropped link."""
        try:
            result = super()._wait_for_process(proc, timeout, **kwargs)
        finally:
            ssh_log = self._take_ssh_log(proc)
        if ssh_log and not self.log_file:  # no run log: ssh's own words stay in the result, as before
            result["output"] = ssh_log + (result.get("output") or "")
        token = getattr(proc, "_hermes_run_token", None)
        output = result.get("output") or ""
        finished = self._cwd_marker in output or self._cwd_marker in result.get("control_lines", {})
        if (result.get("returncode") != 255 or not token or finished
                or result.get("hermes_interrupted") or result.get("hermes_timed_out")):
            return result
        if _MUX_NOT_STARTED in ssh_log:
            result["output"] = (f"[the command never started: ssh could not pass it to its open connection to "
                                f"{self.user}@{self.host} (exit 255): {' / '.join(ssh_log.split(chr(10))).strip(' /')}]")
            result["ssh_not_started"] = True
            return result
        killed = self._remote_group_kill(token, grace=True)
        if killed is False:
            # No completion marker and nothing left running: the command ran ``exit 255`` itself, or
            # the link dropped and the command then died (a chatty one gets SIGPIPE). Name both.
            note = ("[exit 255 without the completion marker: the command exited 255 itself or the ssh "
                    f"connection to {self._target} closed; no remote process is left]")
            result["output"] = f"{output.rstrip(chr(10))}\n{note}" if output.strip() else note
            return result
        fate = ("the remote command was still running and has been killed" if killed
                else "the remote command's state could not be checked")
        note = f"[ssh connection to {self._target} closed before the command finished (exit 255); {fate}]"
        logger.warning("SSH: %s", note)
        result["output"] = f"{output.rstrip(chr(10))}\n{note}" if output.strip() else note
        result["hermes_connection_lost"] = True
        return result

    def _finalizer_cleanup(self) -> None:
        # The fallback dir goes only after the LAST cleanup() (a poller still reconnects through a
        # cleaned-up env), and after it, not before: a weakref finalizer runs ahead of __del__ in
        # cyclic GC and at exit, and sync_back() would then connect through a deleted ControlPath.
        # This runs on the finalizer worker when __del__ hands the cleanup off.
        super()._finalizer_cleanup()
        if getattr(self, "_owns_control_dir", False):
            shutil.rmtree(self.control_dir, ignore_errors=True)

    def cleanup(self):
        self.stop_all_processes()
        if self._sync_manager:
            logger.info("SSH: syncing files from sandbox...")
            self._sync_manager.sync_back()
        # Kills still in flight may ride the ControlMaster ``-O exit`` closes below: let them land
        # first (bounded once for all of them; they were launched concurrently).
        wait_remote_kills(self._pending_remote_kills)
        self._pending_remote_kills = []
        close_shared = True
        if getattr(self, "_socket_ref_held", False):
            self._socket_ref_held = False
            close_shared = _release_control_socket_ref(self.control_socket)
        if not close_shared:
            return
        for socket in self._control_sockets():
            if not socket.exists():
                continue
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                cmd = ["ssh", "-o", f"ControlPath={socket}", "-O", "exit", "--", self._target]
                subprocess.run(cmd, capture_output=True, timeout=5, stdin=subprocess.DEVNULL, check=False)
            with contextlib.suppress(OSError):
                socket.unlink()
