"""Start a sub-agent unit or a worker stub from a folder that holds one commit and never changes (t_7112edac).

A deploy rewrites the checkout under every program that runs from it, and one that loads a module late then mixes two
commits. With ``commit_folders.enabled: true`` in the host's root config, :func:`enter` starts such a child from
``<root>/runtime/hermes-agent-commits/gen-<sha12>/checkout`` instead: the checkout's HEAD, written once
from git's objects beside its final name and then renamed. The gateway itself stays on the checkout.

Work does not depend on it. Without a folder (still building after :data:`WAIT_SECONDS`, a failed build, the limits) the
child starts from the checkout as before, and one line says why. So do all starts during the very first build, which
writes every file; each later folder is a copy of the one before it.

Layout and what is left out are those of a pool host's ``hermes-cli/gen-<sha12>`` (hermes-home
``fleet/linux/kanbanw-mirrors-sync.py``), as is the cleaner's rule: a folder goes only when no process names it.
"""
from __future__ import annotations

import logging
import os
import shutil
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import psutil

from hermes_cli._startup_fast import project_root_str
from hermes_cli.checkout_bytecode import _read_git_revision_fingerprint
from hermes_cli.worktree_cache import _cow_copy, _flock, _git, _must

logger = logging.getLogger(__name__)

WAIT_SECONDS = 4.0          # how long starts wait for one build, counted from its beginning and not per start
RETRY_SECONDS = 300.0       # a failed build is not tried again before this
GRACE_SECONDS = 600.0       # a folder chosen this recently stays: its process may not show yet
MAX_FOLDERS = 12            # of 0.36 GB each with bytecode: 4.4 GB, less where the copies share their blocks
MIN_FREE_BYTES = 10 * 10**9     # no folder is built on a disk with less
LEAVE_OUT = ("apps/desktop", "contributors", "tests")       # as on the pool hosts: 13,000 files instead of 38,000


class NoFolder(Exception):
    """Why this start uses the checkout."""


@dataclass
class _Build:
    started: float = field(default_factory=time.monotonic)
    settled: threading.Event = field(default_factory=threading.Event)     # the folder is there, or ``error`` says why not
    error: str = ""


_BUILDS: dict[Path, _Build] = {}
_BUILDS_LOCK = threading.Lock()


def enabled() -> bool:
    """The switch, from the host's root config.yaml whatever profile this process serves. Read at every start."""
    from hermes_cli.config import ConfigLayer, ConfigStore, OnReadError
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from hermes_constants import get_default_hermes_root

    try:
        section = ConfigStore.for_path(get_default_hermes_root() / "config.yaml").read(
            ConfigLayer.RAW, on_error=OnReadError.EMPTY, readonly=True).get("commit_folders")
    except ConfigBackendUnavailable:
        return False
    return isinstance(section, dict) and section.get("enabled") is True


def folders_root() -> Path:
    """Absolute, for a relative ``HERMES_HOME`` too: a child that starts in its task's workspace must not look there."""
    from hermes_constants import get_default_hermes_root

    return get_default_hermes_root().resolve() / "runtime" / "hermes-agent-commits"


def enter(argv: list[str], env: dict[str, str]) -> bool:
    """Point a child (``<python> -P -m <module> ...``) at its commit's folder: its interpreter in ``argv`` and its
    import path in ``env``. The commit is the checkout's HEAD, or the one the dispatcher tells a host loop's stub to run. False, with both untouched, when it is to start from the checkout."""
    if os.name == "nt" or not enabled():
        return False
    from hermes_cli.kanban_loop_stub import COMMIT_ENV

    root, commit = Path(project_root_str()), ""
    began = time.monotonic()
    try:
        commit = env.get(COMMIT_ENV) or (_read_git_revision_fingerprint(root) or "").rsplit(":", 1)[-1]
        if len(commit) != 40:
            raise NoFolder("the checkout's commit cannot be read")
        python = _python(root, commit)
        checkout = _folder(root, commit)
    except (NoFolder, OSError, RuntimeError) as exc:
        logger.warning("PHASE=commit_folder start=checkout commit=%s: %s", commit[:12] or "-", exc)
        return False
    argv[0] = python
    kept = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p and Path(p) != root]
    env["PYTHONPATH"] = os.pathsep.join([str(checkout), *kept])
    logger.info("PHASE=commit_folder start=folder commit=%s waited=%.1fs", commit[:12], time.monotonic() - began)
    return True


def _python(root: Path, commit: str) -> str:
    """This process's interpreter by the real directory of its venv as the link stands now: the deploy that moved HEAD
    moves it too, and a later move must not reach the child (#1647, #1662). Refused when its packages are not
    ``commit``'s: another install's selection, or a venv built from another ``uv.lock``.

    Only a process that inherited ``HERMES_CHECKOUT_VENV`` from a service is told the checkout's own ``venv``. A ``hermes
    kanban admit`` in a detached job or an ``execute_code`` call is told PM's recorded environment, so that ``venv`` is
    accepted as well when its builder's note says it is ``commit``'s (t_0b9e6377). Without the note it may predate PM."""
    from pm.environments import committed_venv

    if sys.prefix == sys.base_prefix:
        raise NoFolder("this interpreter has no packages of its own")
    named = Path(sys.executable)
    venv = named.parent.parent.resolve()
    selected = committed_venv(root)
    try:
        built_from = (venv / ".uv-lock-blob").read_text(encoding="utf-8-sig").strip()
    except OSError:
        built_from = ""      # only the fleet's venv builder leaves this note
    if selected is not None and selected.resolve() != venv and not (built_from and (root / "venv").resolve() == venv):
        raise NoFolder(f"this install's packages are in {selected}, not in the running venv")
    if built_from and built_from != _lock_blob(root, commit):
        raise NoFolder(f"{venv.name} was not built from this commit's uv.lock")
    return str(venv / named.parent.name / named.name)


def _lock_blob(root: Path, commit: str) -> str:
    return _must(_git("rev-parse", f"{commit}:uv.lock", cwd=root), "reading uv.lock")


def _folder(root: Path, commit: str) -> Path:
    """The checkout in ``commit``'s folder, marked as chosen just now. Builds it when it is missing."""
    gen = folders_root() / f"gen-{commit[:12]}"
    if not _choose(gen):
        with _BUILDS_LOCK:
            build = _BUILDS.get(gen)
            if build is None or (build.settled.is_set() and (
                    not build.error or time.monotonic() - build.started > RETRY_SECONDS)):
                build = _BUILDS[gen] = _Build()
                threading.Thread(target=_run, args=(build, root, commit, gen), name="commit-folder", daemon=True).start()
        if not build.settled.wait(max(0.0, build.started + WAIT_SECONDS - time.monotonic())):
            raise NoFolder("its folder is still being built")
        if build.error:
            raise NoFolder(f"its folder could not be built: {build.error}")
        if not _choose(gen):
            raise NoFolder("its folder is gone")
    return gen / "checkout"


def _choose(gen: Path) -> bool:
    import fcntl

    if not gen.is_dir():
        return False
    with _flock(gen.parent / ".choose.lock", fcntl.LOCK_EX, 1.0) as held:
        if not held:
            raise NoFolder("the folders are locked")
        try:
            os.utime(gen)
        except FileNotFoundError:
            return False
    return True


def _run(build: _Build, root: Path, commit: str, gen: Path) -> None:
    import fcntl

    try:
        gen.parent.mkdir(parents=True, exist_ok=True)
        with _flock(gen.parent / ".build.lock", fcntl.LOCK_EX, 60.0) as held:
            if not held:
                raise RuntimeError("another process is building")
            if not gen.is_dir():     # else another process built it meanwhile
                _check_limits(gen.parent)
                _write(root, commit, gen)
            build.settled.set()
            _compile(gen / "checkout")
            clean(gen.parent)       # last: reading every process and deleting 17,000 files takes longer than a start waits
    except Exception as exc:  # health: allow BLE001 -- a background thread: the starts that wait for it report this
        build.error = " ".join(f"{type(exc).__name__}: {exc}".split())[:300]
        logger.warning("PHASE=commit_folder build of %s failed: %s", gen.name, build.error)
    finally:
        build.settled.set()


def _check_limits(folders: Path) -> None:
    def count() -> int:
        return len(list(folders.glob("gen-*")))

    if count() >= MAX_FOLDERS:
        clean(folders)
        if count() >= MAX_FOLDERS:
            raise RuntimeError(f"{count()} folders are still in use; the limit is {MAX_FOLDERS}")
    if (free := shutil.disk_usage(folders).free) < MIN_FREE_BYTES:
        raise RuntimeError(f"only {free / 1e9:.1f} GB free on this disk")


# A copied file keeps its time and size but not its inode: git then need not read all 13,000 again.
_GIT_OPTIONS = tuple(part for option in (
    "core.hooksPath=/dev/null", "core.sparseCheckout=true", "core.sparseCheckoutCone=false", "core.trustctime=false",
    "core.checkStat=minimal", "checkout.workers=8", "advice.detachedHead=false") for part in ("-c", option))


def _write(root: Path, commit: str, gen: Path) -> None:
    """``commit`` in a repository of its own that borrows the checkout's objects, written beside ``gen`` and then renamed.
    From a copy-on-write copy of the newest folder when there is one: on a Mac 2 s, not 8 to 26."""
    from hermes_cli.main_web_build import _record_bytecode_fingerprint

    began, how = time.monotonic(), "a copy"
    stage = gen.parent / f".build-{gen.name}"
    checkout = stage / "checkout"
    objects = _must(_git("rev-parse", "--path-format=absolute", "--git-path", "objects", cwd=root), "finding the objects")
    setup = {"objects/info/alternates": f"{objects}\n",
             "info/sparse-checkout": "/*\n" + "".join(f"!/{d}/\n" for d in LEAVE_OUT)}
    try:
        try:
            _copy_newest(gen.parent, stage, setup)
            _move(checkout, commit)
        except (OSError, RuntimeError, ValueError) as exc:
            how = f"every file ({exc})"
            shutil.rmtree(stage, ignore_errors=True)
            _must(_git("init", "-q", "--template=", str(checkout)), "git init")
            for name, text in setup.items():
                path = checkout / ".git" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            _must(_git(*_GIT_OPTIONS, "checkout", "-q", "--detach", commit, cwd=checkout), f"checkout of {commit[:12]}")
            _compile(checkout)      # before it has its name: a unit imports everything, and would compile it all alone
        _record_bytecode_fingerprint(checkout)      # else the first CLI start here removes every __pycache__
        os.rename(stage, gen)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    logger.info("PHASE=commit_folder built %s in %.1fs from %s", gen.name, time.monotonic() - began, how)


def _copy_newest(folders: Path, stage: Path, setup: dict[str, str]) -> None:
    gens = [g for g in folders.glob("gen-*") if (g / "checkout" / ".git").is_dir()]
    if not gens:
        raise ValueError("no folder to copy")
    newest = max(gens, key=lambda g: g.stat().st_mtime)
    if any((newest / "checkout" / ".git" / name).read_text(encoding="utf-8-sig") != text for name, text in setup.items()):
        raise ValueError(f"{newest.name} was set up differently")
    stage.mkdir()
    _cow_copy(newest, ["checkout"], stage)


def _move(checkout: Path, commit: str) -> None:
    """A copied folder to ``commit``. Its bytecode stays, and is valid for each file git does not rewrite."""
    gone = _must(_git("diff", "--name-only", "--no-renames", "--diff-filter=D", "-z", "HEAD", commit, cwd=checkout), "git diff")
    _must(_git(*_GIT_OPTIONS, "checkout", "-q", "--force", "--detach", commit, cwd=checkout), f"checkout of {commit[:12]}")
    _must(_git(*_GIT_OPTIONS, "clean", "-ffdxq", "-e", "__pycache__", cwd=checkout), "git clean")
    checkout = checkout.resolve()
    for name in filter(None, gone.split("\0")):      # a directory left with bytecode only would import as an empty package
        folder = (checkout / name).parent
        while folder != checkout and folder.is_dir() and folder.resolve() == folder and {p.name for p in folder.iterdir()} <= {"__pycache__"}:
            shutil.rmtree(folder)
            folder = folder.parent


def _compile(checkout: Path) -> None:
    """Bytecode for the files that have none. After a copy, those are the few the commits differ in."""
    from hermes_cli.update_cmd_maint import _compile_checkout_bytecode

    _compile_checkout_bytecode(checkout, force=False)


def clean(folders: Path) -> list[str]:
    """Remove every folder that no process uses, except the newest and those chosen in the last :data:`GRACE_SECONDS`.
    The names removed. Only under the build lock: what a build or a removal that was killed left is removed as well."""
    import fcntl

    for left in folders.glob(".build-*"):
        shutil.rmtree(left, ignore_errors=True)
    by_age = sorted((g for g in folders.glob("gen-*") if g.is_dir()), key=lambda g: g.stat().st_mtime)
    idle = [g for g in by_age[:-1] if time.time() - g.stat().st_mtime > GRACE_SECONDS]
    if idle:
        used = _in_use(idle)
        with _flock(folders / ".choose.lock", fcntl.LOCK_EX, 5.0) as held:
            idle = [g for g in idle if held and g not in used and time.time() - g.stat().st_mtime > GRACE_SECONDS]
            for gen in idle:
                os.rename(gen, folders / f".gone-{gen.name}")
    for gone in folders.glob(".gone-*"):
        shutil.rmtree(gone, ignore_errors=True)
    if idle:
        logger.info("PHASE=commit_folder removed %s", " ".join(g.name for g in idle))
    return [g.name for g in idle]


def _in_use(gens: list[Path]) -> set[Path]:
    """Those a process of this user names in its arguments or its environment (a child's ``PYTHONPATH``, which its own
    children inherit). All of them when a process that may be such a child cannot be read."""
    used: set[Path] = set()
    for process in psutil.process_iter():
        try:
            if process.uids().real != os.getuid():  # windows-footgun: ok -- enter() refuses Windows
                continue
            text = "\0".join([*process.cmdline(), *process.environ().values()])
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        except (psutil.AccessDenied, OSError):
            if not _may_be_a_child(process):
                continue
            logger.warning("PHASE=commit_folder kept every folder: process %d cannot be read", process.pid)
            return set(gens)
        used.update(g for g in gens if f"{g}{os.sep}" in text)
    return used


def _may_be_a_child(process: psutil.Process) -> bool:
    """False for what is no Python, and for a Python outside any venv: :func:`enter` starts a venv's. The CI test gate's
    meter is such a one, always running and never readable."""
    try:
        if "python" not in process.name().lower():
            return False
        python = Path((process.cmdline() or [""])[0])
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return False
    except (psutil.AccessDenied, OSError):
        return True
    return not python.is_absolute() or (python.parent.parent / "pyvenv.cfg").exists()
