"""The source swap of ``hermes update``: a release that does not compile, and its rollback (cells and contract: ``_hostile_commit``)."""

from __future__ import annotations

import subprocess

from tests.e2e.core.upgrade import _install_helpers as I
from tests.e2e.core.upgrade.git._hostile_commit import (
    _head,
    _hostile_git,
    _launch,
    _release,
    _tracked_dirty,
    _update,
    installed,
    provider,
    pytestmark,
    world,
)
from tests.e2e.core.upgrade.pm import _pm as P


def test_syntax_error_target_is_refused_before_head_moves(world):
    sb = world["sb"]
    pre = _head(sb)
    constants = I.git("show", "main:hermes_constants.py", cwd=world["origin"])
    _release(world, {"hermes_constants.py": constants + "\ndef broken(:\n"})
    reflog_before = I.git("reflog", "-n", "20", "--format=%H %gs", cwd=sb.checkout)
    refused = _update(sb)
    reflog_after = I.git("reflog", "-n", "20", "--format=%H %gs", cwd=sb.checkout)
    assert refused.returncode != 0 and _head(sb) == pre, I.describe(refused)
    assert reflog_after == reflog_before, (
        "HEAD moved onto the uncompilable release before the syntax guard refused it:\n"
        + reflog_after.replace(reflog_before, "").strip() + "\n" + I.describe(refused))


def test_kill_during_syntax_rollback_lands_on_the_pre_update_commit(world):
    """A broken release the preflight cannot see (its target read is answered with the old file)
    is rolled back by the post-pull guard; the updater dies while ``reset --hard`` is writing the old
    files back. The next launch must finish on the pre-update commit, not restore the broken one."""
    sb = world["sb"]
    pre = _head(sb)
    constants = I.git("show", "main:hermes_constants.py", cwd=world["origin"])
    broken = _release(world, {"hermes_constants.py": constants + "\ndef broken(:\n",
                              "e2e_rollback_extra.py": "X = 1\n"})
    _hostile_git(world, 'case " $* " in *" show "*":hermes_constants.py "*) "$REAL" show HEAD:hermes_constants.py; '
                        'exit $?;; '
                        '*" cat-file --batch "*) sed "s#^[^ ]*:hermes_constants.py\\$#HEAD:hermes_constants.py#" | "$REAL" "$@"; exit $?;; '
                        '*" reset --hard "*) "$REAL" show "${@: -1}:hermes_constants.py" > hermes_constants.py; '
                        'kill -KILL $PPID; exit 137;; esac')
    killed = _update(sb)
    _hostile_git(world, "")
    assert "syntax error" in (killed.stdout or "") + (killed.stderr or ""), (
        "harness: the post-pull guard did not fire\n" + I.describe(killed))
    assert (sb.checkout / "e2e_rollback_extra.py").exists(), "harness: the kill did not land mid-rollback\n" + I.describe(killed)
    launch = _launch(sb, "first launch after a kill during the syntax rollback")
    assert _head(sb) == pre and not _tracked_dirty(sb) and not (sb.checkout / "e2e_rollback_extra.py").exists(), (
        f"the launch after a kill mid-rollback did not land on {pre[:10]} (HEAD {_head(sb)[:10]}, broken "
        f"{broken[:10]}; tracked changes {_tracked_dirty(sb)!r})\n" + P.diagnostics(sb, killed, launch))


# Run by the git shim inside the sandbox: start the real git under an inotify watch on its git dir and
# SIGKILL it the moment ``index.lock`` is created (git then holds the lock and has not moved HEAD).
_GIT_KILLER = r"""
import ctypes, os, signal, struct, subprocess, sys
real, args = sys.argv[1], sys.argv[2:]
git_dir = subprocess.run([real, "rev-parse", "--absolute-git-dir"], capture_output=True, text=True).stdout.strip()
libc = ctypes.CDLL(None, use_errno=True)
fd = libc.inotify_init1(0)
libc.inotify_add_watch(fd, git_dir.encode(), 0x100)  # IN_CREATE
git = subprocess.Popen([real, *args])
while git.poll() is None:
    buf, i = os.read(fd, 4096), 0
    while i < len(buf):
        length = struct.unpack_from("iIII", buf, i)[3]
        name, i = buf[i + 16:i + 16 + length].rstrip(b"\0"), i + 16 + length
        if name == b"index.lock":
            os.kill(git.pid, signal.SIGKILL)
            git.wait()
            sys.exit(137)
sys.exit(git.returncode)
"""


def test_git_killed_inside_the_rollback_reset_is_finished_by_the_next_launch(world):
    sb = world["sb"]
    pre = _head(sb)
    # A critical module the launcher imports only after the launch-time repair ran (the launcher's own
    # first import, hermes_constants, is a documented limit: a broken copy dies before any repair).
    tools = I.git("show", "main:model_tools.py", cwd=world["origin"])
    broken = _release(world, {"model_tools.py": tools + "\ndef broken(:\n",
                              "e2e_rollback_reset_extra.py": "X = 1\n"})
    killer = world["root"] / "git_killer.py"
    killer.write_text(_GIT_KILLER, encoding="utf-8")
    once = sb.root / "rollback-reset-killed"  # the sandbox can write only under its own root
    # The preflight reads the old file (so the broken release passes it); the rollback's first step,
    # `reset -q <pre>` (HEAD and index, no file), runs once under the killer.
    _hostile_git(world, 'case " $* " in *" show "*":model_tools.py "*) "$REAL" show HEAD:model_tools.py; '
                        'exit $?;; '
                        '*" cat-file --batch "*) sed "s#^[^ ]*:model_tools.py\\$#HEAD:model_tools.py#" | "$REAL" "$@"; exit $?;; '
                        f'*" reset -q {pre} "*) if [ ! -e "{once}" ]; then : > "{once}"; '
                        f'exec "{sb.python}" "{killer}" "$REAL" "$@"; fi;; esac')
    killed = _update(sb)
    _hostile_git(world, "")
    output = (killed.stdout or "") + (killed.stderr or "")
    lock = sb.checkout / ".git" / "index.lock"
    assert "syntax error" in output and once.exists(), "harness: the rollback reset never ran\n" + I.describe(killed)
    assert lock.exists() and _head(sb) == broken, (
        "harness: the kill did not land while git held index.lock\n" + I.describe(killed))
    assert killed.returncode != 0 and "Rollback complete" not in output, (
        "the updater reported a rollback that never happened\n" + I.describe(killed))
    assert (sb.checkout / ".git" / "hermes-update-pull").is_file(), (
        "the killed rollback erased its own recovery record while HEAD is still the broken release\n"
        + I.describe(killed))

    launch = _launch(sb, "first launch after git was killed inside the rollback")
    assert _head(sb) == pre and not _tracked_dirty(sb) and not lock.exists(), (
        f"the launch did not finish the rollback to {pre[:10]} (HEAD {_head(sb)[:10]}, broken {broken[:10]}, "
        f"lock {lock.exists()}, tracked changes {_tracked_dirty(sb)!r})\n" + P.diagnostics(sb, killed, launch))
    assert not (sb.checkout / "e2e_rollback_reset_extra.py").exists()
    assert not (sb.checkout / ".git" / "hermes-update-pull").exists()
