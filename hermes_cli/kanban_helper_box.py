"""What a card-event helper sees of its pool host: its run, the code it runs, and no login of the account.

A helper has a shell, and for most event types it reads text people outside the fleet wrote. The account it runs under has ssh keys that
open a shell on other computers, the board's home among them, and the far end cannot tell a helper's connection from a
worker's. So the keys are not there: :func:`boxed` starts the helper's loop under ``bwrap`` with a file system made of
the lists below and nothing else. Not in it: the rest of the account's home (keys, logins, other runs), ``/run`` (the
agent, user manager and docker sockets), other processes, and root through ``sudo`` (bwrap sets no_new_privs). Its one way to the
board is its link, whose far end checks the helper's grant (``kanban_helper_record``).

The run's directory is read by processes outside the box that follow what is in it, so the box can write two files of
it, each mounted by itself: it cannot put a link in their place. The network is the host's: the model lanes are there.

A host without ``bwrap`` (macOS) starts no helper that needs the box. In the box no file belongs to root, because its user
namespace knows one user: a tool gate that insists on root's ownership of its own files refuses every call here.
Standard library only, as ``kanban_loop_attach``.
"""
from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

SYSTEM = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/opt/hermes-gate", "/run/systemd/resolve", *(f"/etc/{n}" for n in (
    "alternatives", "bash.bashrc", "ca-certificates", "fonts", "gitconfig", "group", "host.conf", "hosts", "inputrc",
    "ld.so.cache", "ld.so.conf", "ld.so.conf.d", "locale.alias", "localtime", "mime.types", "nsswitch.conf", "passwd",
    "profile", "profile.d", "protocols", "resolv.conf", "services", "ssl", "terminfo", "timezone")))
#: Under ``~/.hermes-worker``: the code, its interpreter and tools, the skills and the repositories' mirrors.
WORKER = ("hermes-cli", "uv", "bin", "tools", "share", "skills-shared", "git-hooks", "mirrors")
WRITES = ("req", "why")     # of the run's directory
#: Names of this connection's environment that lead to a socket or a directory that is not in the box.
UNSET = ("SSH_AUTH_SOCK", "SSH_CONNECTION", "SSH_CLIENT", "SSH_ORIGINAL_COMMAND", "DBUS_SESSION_BUS_ADDRESS",
         "XDG_RUNTIME_DIR", "DOCKER_HOST")
GH_SECONDS = 30


def _gh_cache() -> Path:
    """Where the host's ``gh`` keeps the bot's short-lived GitHub tokens. Asked for one here: it mints them over ssh."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(["gh", "auth", "token"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=GH_SECONDS, check=False)
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "fleet-gh"


def require() -> str:
    """Path of ``bwrap``; SystemExit on a host that has none, before anything of the run exists."""
    found = shutil.which("bwrap", path="/usr/bin:/bin") if sys.platform == "linux" else None
    if not found:
        raise SystemExit("loop host: no bwrap here, and a card-event helper runs only inside it; nothing was started")
    return found


def boxed(at: Path, command: list[str]) -> list[str]:
    """``command``, the loop of the run directory ``at``, in its box. ``at`` is the run's final path."""
    home = Path.home()
    worker = home / ".hermes-worker"
    argv = [require(), "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--die-with-parent", "--proc", "/proc",
            "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", str(home)]   # no-tmp: ok — the box's own empty one, in memory
    for path in (*SYSTEM, *(str(worker / name) for name in WORKER), str(_gh_cache())):
        argv += ["--ro-bind-try", path, path]
    argv += ["--ro-bind", str(at), str(at), "--bind", str(at / "runs"), str(worker / "runs")]
    for name in WRITES:
        argv += ["--bind", str(at / name), str(at / name)]
    for name in UNSET:
        argv += ["--unsetenv", name]
    # no-tmp: ok — as above; the login shell's scratch directory is not in the box
    return [*argv, "--setenv", "TMPDIR", "/tmp", "--chdir", str(home), "--", *command]
