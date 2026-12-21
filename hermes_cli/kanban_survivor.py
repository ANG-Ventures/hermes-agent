"""Durable Git survivors shared by completion and workspace reclamation.

A remote HEAD only protects a CLEAN tree. Otherwise save a binary Git patch
against a published ancestor, or a self-contained bundle when none survives.
"""
from __future__ import annotations

import concurrent.futures
import contextvars
import errno
import fnmatch
import hashlib
import itertools
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
from urllib.parse import unquote, urlsplit

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_external_survivor as _ext
from hermes_cli.cli_hint import hint_arg

_log = logging.getLogger(__name__)


class SurvivorUnavailable(ValueError):
    """Completion/reclamation must retain the workspace for recovery.

    ``override_hint`` is deliberately NOT part of ``str(self)``. The refusal
    text is persisted as ``held_reason`` and replayed to a worker's model by
    ``kanban_show``, so anything baked into the message reaches readers the
    raising process never inspected. The hint is rendered at the CLI boundary
    instead, where the environment being tested is the one actually reading.
    """

    override_hint = ""


log = logging.getLogger(__name__)

def _git_env(env=None, *, lazy_fetch=False):
    """The environment every survivor git call runs with.

    * ``GIT_NO_REPLACE_OBJECTS``: local replace refs can substitute another
      tree for the only raw commit; authority reads inspect raw objects.
    * ``GIT_NO_LAZY_FETCH`` (git >= 2.44; older git ignores it and is merely
      slow): a "does THIS repository hold X" probe must never go to the
      network. In a ``blob:none``/promisor clone ``cat-file`` on an advertised
      head the store lacks triggers an on-demand fetch per SHA -- measured 36 s
      for 32 missing heads on t_fc150853's workspace, past the 30 s ``_git``
      timeout, which surfaced as the bare "capture failed" (Argus r1 F2).
      Only content materialisation (``_snapshot``) may opt back in.
    * Discovery overrides (``GIT_DIR``/``GIT_WORK_TREE``/...) INHERITED from
      the caller are dropped: they re-point ``git -C <repo>`` at another tree.
      Values a caller sets on purpose (``_snapshot``'s ``GIT_INDEX_FILE``)
      differ from ``os.environ`` and are kept.
    """
    base = dict(os.environ if env is None else env)
    for key in _ext._DISCOVERY_ENV:
        if key in base and base[key] == os.environ.get(key):
            base.pop(key)
    base["GIT_NO_REPLACE_OBJECTS"] = "1"
    if lazy_fetch:
        base.pop("GIT_NO_LAZY_FETCH", None)
    else:
        base["GIT_NO_LAZY_FETCH"] = "1"
    return base


def _git(repo, *args, env=None, check=True, input=None, timeout=30, lazy_fetch=False,
         network=False):
    # ``-C`` names the repository; ``cwd`` is pinned to a neutral directory so
    # nothing about the CALLER's cwd (a scratch workspace under the tripwire
    # gitfile, Argus r1 F1) can influence discovery. The path is made absolute
    # against the process cwd first, so a relative ``repo`` keeps its meaning.
    argv = ["git", "-C", os.path.abspath(str(repo)), *args]
    git_env = _git_env(env, lazy_fetch=lazy_fetch)
    if network:
        result = _run_network(argv, input=input, timeout=timeout, env=git_env)
    else:
        result = subprocess.run(
            argv, stdin=subprocess.DEVNULL if input is None else None,
            input=input, cwd=_ext.neutral_cwd(),
            capture_output=True, timeout=timeout, env=git_env,
        )
    if check and result.returncode:
        # Git stderr can contain credential-bearing remote URLs, so it is never
        # persisted. The subcommand and returncode are safe to include in the
        # hold; the stderr goes to the log through the existing redaction path.
        #
        # Without this, every occurrence costs an attribution pass. A failure
        # that is purely environmental (t_169d6e46: a concurrent pytest session
        # deleting this repo's tmp_path, so git exits 128 "cannot change to
        # '<path>': No such file or directory") is indistinguishable from a real
        # capture defect when the caller receives only the old bare
        # "survivor_unavailable: git inspection failed".
        log.warning(
            "kanban survivor: git %s failed rc=%s in %s: %s",
            args[0] if args else "?", result.returncode, _ext.redact(str(repo)),
            _ext.redact(result.stderr.decode("utf-8", "replace").strip()),
        )
        raise SurvivorUnavailable(
            f"survivor_unavailable: git {args[0] if args else '?'} failed (rc={result.returncode})"
        )
    return result


class _ProbeGroup:
    """Network git processes started for one batch of live probes.

    `stop` kills every one (and any started later) so abandoned probes end
    now instead of at their own timeout.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._procs = set()
        self.stopped = False

    def add(self, proc):
        with self._lock:
            if not self.stopped:
                self._procs.add(proc)
                return True
        _kill_group(proc)
        return False

    def discard(self, proc):
        with self._lock:
            self._procs.discard(proc)

    def stop(self):
        with self._lock:
            self.stopped = True
            procs, self._procs = list(self._procs), set()
        for proc in procs:
            _kill_group(proc)


_probe_group = contextvars.ContextVar("kanban_survivor_probe_group", default=None)

# POSIX contains a probe in its own session (killpg); Windows in a Job Object.
_POSIX_GROUPS = hasattr(os, "killpg")


def _kill_group(proc):
    """SIGKILL ``proc``'s whole process group: git's transport helper
    (`git remote-https`, `remote-ext`) is a grandchild that a plain
    ``proc.kill()`` orphans to init with its socket open. The group is killed
    even after git itself has exited: a descendant can outlive it holding
    git's stderr pipe, and nothing else would ever end it.

    Windows has no process groups: closing the probe's Job Object
    (KILL_ON_JOB_CLOSE) ends every process in it, ssh / remote-https included,
    whatever their parent. ``proc.kill()`` alone would end git only."""
    job = getattr(proc, "_kanban_job", None)
    if job is not None:
        try:
            job.close()
        except OSError:
            pass
    try:
        if _POSIX_GROUPS:
            os.killpg(proc.pid, getattr(signal, "SIGKILL", signal.SIGTERM))
        elif proc.poll() is None:
            proc.kill()
    except (ProcessLookupError, PermissionError):
        pass


# Windows: how long `_reap` waits for the reader threads after the job is gone.
_REAP_DRAIN = 2.0


def _reap(proc):
    """Wait for a killed ``proc`` without an unbounded read of its pipes: a
    descendant that left the group could still hold them open, so
    ``communicate()`` here could block forever (``subprocess.run`` does the
    same on POSIX).

    On Windows a timed-out ``communicate()`` leaves reader threads blocked in
    ``read()``, and closing a pipe they hold waits on that read. The job close
    has ended every writer, so a bounded ``communicate`` joins them; if one is
    still blocked the pipes are abandoned rather than waited on."""
    proc.wait()
    if getattr(proc, "_kanban_job", None) is not None:
        try:
            proc.communicate(timeout=_REAP_DRAIN)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            return
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe is not None:
            pipe.close()


def _spawn_network(argv, *, cwd, **kwargs):
    """POSIX: a new session, so `_kill_group` can killpg it. Windows: a Job
    Object, assigned while the child is still suspended, so nothing it starts
    can escape `_kill_group`. `cwd` is required: the survivor path never runs
    a subprocess in the caller's cwd."""
    if _POSIX_GROUPS:
        return subprocess.Popen(argv, start_new_session=True, cwd=cwd, **kwargs)
    from hermes_cli._subprocess_compat import windows_hide_flags
    from hermes_cli.local_runtime.processes import spawn_server

    proc, job = spawn_server(argv, creationflags=windows_hide_flags(), cwd=cwd, **kwargs)
    proc._kanban_job = job
    return proc


def _run_network(argv, *, input, timeout, env):
    """`subprocess.run` for a git command that talks to a remote, in its own
    session so a timeout (or an abandoned probe) kills the transport helper too."""
    group = _probe_group.get()
    if group is not None and group.stopped:
        raise subprocess.TimeoutExpired(argv, 0)
    proc = _spawn_network(
        argv, stdin=subprocess.DEVNULL if input is None else subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=_ext.neutral_cwd(), env=env,
    )
    if group is not None:
        group.add(proc)
    try:
        try:
            stdout, stderr = proc.communicate(input, timeout=timeout)
        except BaseException:
            _kill_group(proc)
            _reap(proc)
            raise
    finally:
        if group is not None:
            group.discard(proc)
    job = getattr(proc, "_kanban_job", None)
    if job is not None:
        job.close()     # anything git left behind goes with the job
    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


def _alternates(repo):
    """Object stores this repo BORROWS from, newest-first as Git reads them.

    A clone made from a local path with `--shared` or `--reference` does not
    copy the lender's objects: it records the lender here. (A plain
    `git clone <local-path>` does NOT -- measured on git 2.53.0, it hardlinks
    and writes no alternates file at all.) When the lender is later pruned or
    reaped the borrower silently becomes unreadable, which is the upstream
    cause of a broken object store inside a scratch workspace -- so the
    lender's path is the single most useful thing to name.
    """
    location = _git(repo, "rev-parse", "--path-format=absolute", "--git-path",
                    "objects/info/alternates", check=False)
    if location.returncode:
        return []
    path = location.stdout.decode("utf-8", "replace").strip()
    try:
        lines = Path(path).read_text(encoding="utf-8-sig", errors="replace").splitlines() if path else []
    except OSError:
        return []
    return [line.strip() for line in lines if line.strip() and not line.startswith("#")]


def _lender(repo, workspace):
    """The first borrowed object store and whether it lives inside `workspace`.

    A lender INSIDE the same workspace is the reapable shape: the sibling clone
    it borrows from is itself disposable, so this repo is doomed the moment that
    sibling is pruned or reclaimed. That is the upstream CAUSE of the broken
    store, not the symptom.
    """
    lenders = _alternates(repo)
    if not lenders:
        return None, False
    try:
        inside = Path(lenders[0]).resolve().is_relative_to(Path(workspace).resolve())
    except (OSError, ValueError):
        inside = False
    return lenders[0], inside


def _warn_borrowed_from_workspace(repo, key, workspace):
    """Record at baseline that a repo's objects are on loan from a reapable sibling.

    Deliberately a warning, not a refusal: `record_baseline` runs before
    dispatch and a refusal here would make the card unspawnable over a clone
    layout that is usually fine. What it buys is attribution -- when the
    borrower later fails its completion, the dispatch-time log already names
    the lender that was always going to be reaped.
    """
    lender, inside = _lender(repo, workspace)
    if lender and inside:
        log.warning(
            "kanban survivor: %s borrows objects from %s inside the same workspace; "
            "reaping the lender will make this repo unreadable",
            key, _ext.redact(lender),
        )


def _advertised_head(repo, workspace, head):
    """The durable remote ref that already carries `head`, or None.

    Deliberately an EXACT tip match: ancestry (`merge-base --is-ancestor`) needs
    the local objects that are, by construction, the ones we cannot read here.
    `ls-remote` needs none of them.
    """
    for ref in _published_refs(repo, workspace):
        if ref["sha"] == head:
            return ref
    return None


def _object_store_broken(repo):
    """True when Git cannot walk the objects reachable from HEAD.

    Cheap on purpose (one commit's worth of tree walk, not a full `fsck`):
    this only runs after a capture has ALREADY failed, so it is a classifier,
    not a gate on the happy path.
    """
    if _git(repo, "rev-parse", "--verify", "HEAD", check=False).returncode:
        return False  # no commit yet: nothing borrowed can be missing
    return bool(
        _git(repo, "cat-file", "-e", "HEAD^{tree}", check=False).returncode
        or _git(repo, "rev-list", "--objects", "--no-object-names",
                "--max-count=1", "HEAD", check=False).returncode
    )


def _explain_broken_object_store(repo, key, workspace, bases=()):
    """Re-raise a failed capture with a diagnosis instead of the bare constant.

    `_git(check=True)` collapses every non-zero rc into
    "survivor_unavailable: git inspection failed" (the detail is log-only,
    because git stderr can carry credential-bearing remote URLs). For a broken
    object store that costs the operator a full manual forensics pass -- on
    t_85cc093e round 11 it cost ~15 minutes to establish facts this function
    already has: WHICH repo, WHICH lender, and whether the committed work is
    published. The repo key is workspace-relative and the lender is a local
    filesystem path; neither is credential-bearing, so both are safe to persist.

    Returns (raising nothing) when the store reads fine, so any other failure
    keeps today's constant message and today's behaviour. Fail-closed is
    preserved either way: this never skips a repo, it only explains the refusal
    and names the remedy (quarantine by MOVING, never deleting).
    """
    if not _object_store_broken(repo):
        return
    sha = _git(repo, "rev-parse", "--verify", "HEAD", check=False).stdout.decode().strip()
    where = "." if key == "." else f"./{key}"
    lender, inside = _lender(repo, workspace)
    if lender:
        scope = "sibling clone inside this workspace" if inside else "external"
        cause = f"likely a pruned `alternates` lender ({scope}: {_ext.redact(lender)})"
    else:
        cause = "objects are missing from this repository"
    published = _advertised_head(repo, workspace, sha)
    if published:
        remedy = (f"HEAD {sha[:12]} is advertised at {published['remote']}/{published['branch']}, "
                  "so its committed work is published; if the remaining local changes are "
                  f"disposable, MOVE {where} out of the workspace (never delete it) and retry")
        if key in bases:
            # `preserve` has a SECOND fail-closed gate: a repo recorded at
            # dispatch that is no longer present raises "recorded repository
            # missing", which says nothing about the quarantine that caused it.
            # Following the MOVE advice alone would just trade one refusal for
            # a more confusing one, so the remedy has to name both steps. The
            # gate itself stays closed -- only the message gets honest.
            remedy += (f" -- {where} was recorded at dispatch, so the retry must PAIR the move "
                       "with --survivor-pr <owner/repo#N> or --survivor-ref <repo-url>#<sha> "
                       "or it will refuse again with 'recorded repository missing'")
    else:
        remedy = (f"HEAD {sha[:12]} is not advertised on any durable remote -- do not delete "
                  f"{where}; restore the missing objects first")
    log.warning("kanban survivor: unreadable object store in %s (%s)", _ext.redact(str(repo)), cause)
    raise SurvivorUnavailable(
        f"survivor_unavailable: git cannot read the objects reachable from HEAD in {where} -- "
        f"broken object store, {cause}. {remedy}."
    )


# Directories that cannot hold a survivor because their contents are DERIVED:
# a package manager, an interpreter or a linter can regenerate every byte. They
# are pruned so the walk never descends into them.
#
# The set is deliberately narrow, and the narrowness is the point. Pruning by
# "this subtree is big" is what a reader reaching for a fix naturally proposes
# (t_6c46905a proposed exactly `.worktrees`, `kanban`, `var`, `wt`, `plans`,
# `skills-shared`, `sessions`, `runs`, `logs`, `backups`) and it is UNSOUND:
# measured against every `bases` row on the live board, that list drops 691 of
# the 832 recorded repository keys -- i.e. it prunes away the repositories the
# walk exists to find, silently turning a HOLD into a delete for real unpushed
# work. `kanban/workspaces/*` alone holds 422 recorded repos, and `.worktrees`
# is where the dispatcher puts every worktree card.
#
# This set instead drops 0 of those 832 keys, so it can never lose a survivor,
# and it is still worth ~10% of the entries on a real worktree workspace
# (measured 2,128/21,877 on t_dbfa8eb2, 353/4,124 on t_19f4a9d3). Anything
# added here must be re-measured the same way: coverage first, speed second.
_DERIVED_DIRS = frozenset({
    "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    ".venv", ".venvs", "venv",
})

# Probe/test RESIDUE (t_71ed4ae8): an UNTRACKED entry under one of these directories, or a file matching
# one of these names, is not work. A tree whose ONLY dirt is residue is clean for survivorship: the
# residue is rmtree'd with the tree and never preserved. `_REMOTE_PROOF` inlines the same two tuples
# (pinned by tests/hermes_cli/test_kanban_survivor_residue.py); the fleet copy with the reaper's wider
# list is hermes-home scripts/lib/tree_residue.py.
_RESIDUE_DIRS = ("__pycache__", ".pytest_cache", ".venv", "node_modules", ".mypy_cache", ".ruff_cache")
_RESIDUE_FILES = ("*.pyc", ".coverage")


def _is_residue(path):
    """A status path is residue when a DIRECTORY component is a residue dir, or a file's name matches.
    A plain FILE named `__pycache__` or `.venv` is a real edit."""
    parts = [p for p in path.rstrip("/").split("/") if p]
    dirs = parts if path.endswith("/") else parts[:-1]
    return bool(parts) and (any(p in _RESIDUE_DIRS for p in dirs) or (
        not path.endswith("/") and any(fnmatch.fnmatchcase(parts[-1], f) for f in _RESIDUE_FILES)))


def _holds_repo(d, seen=None):
    """A `dir/` status record is collapsed: git does not descend into a nested repository (a vendored
    checkout or editable install under .venv/node_modules), so its unpushed work is invisible. Walk it
    (no symlinks) and treat any `.git`, dir or file, as work.

    `seen` ({root: verdict}) is shared across ONE status-record scan: every record under the same
    residue root has the same verdict, and re-walking the root once per record was quadratic (a
    25,947-file node_modules listed file by file took the remover past its 900 s limit, t_2bf18272).
    The remote proof's `h()` keeps the same per-root memo. The key is the case-preserving path
    string: a Windows `Path` compares case-insensitively, so `A/node_modules` and `a/node_modules`
    on a case-sensitive directory would share one verdict."""
    # --untracked-files=all can enumerate individual files inside a bare repo.
    # Inspect the entire residue ancestor, not just collapsed dir/ records.
    d = Path(d)
    roots = [p for p in (d, *d.parents) if p.name in _RESIDUE_DIRS]
    if not roots:
        return False
    root = roots[-1]
    key = os.fspath(root)
    if seen is not None and key in seen:
        return seen[key]
    def unreadable(error):
        raise error  # an incomplete walk is not proof of absence; nothing is memoised
    verdict = False
    for _here, dirs, files in os.walk(root, onerror=unreadable):
        if (".git" in dirs or (".git" in files and _gitfile_or_unreadable(Path(_here) / ".git"))
                or ("HEAD" in files and "objects" in dirs and "refs" in dirs)):
            verdict = True
            break
    if seen is not None:
        seen[key] = verdict
    return verdict


def _gitfile_or_unreadable(path):
    """A ``.git`` FILE counts as a repository unless it is readable and not a gitfile (see _git_marker)."""
    try:
        with open(path, "rb") as fh:
            return fh.read(7) == b"gitdir:"
    except OSError:
        return True


_STATUS_CACHE: dict = {}


def _status_records(repo):
    """The one `git status` the residue proof reads (porcelain v1, every untracked + ignored entry,
    submodules not ignored). Memoised per repo path for ONE preserve / remove_workspace_dir call
    (cleared at their entry; a cache that outlived a completion would judge a later tree on stale
    records): the per-repo completion path reads it for the dirty check, `_residue_only` and
    `_residue_nested_repo`, and one extra spawn per repo pushed `complete_task` past the spawn
    ceiling the ref-cost test pins (test_complete_is_not_starved_by_ref_count: < 45 for 60 heads)."""
    key = os.fspath(repo)
    hit = _STATUS_CACHE.get(key)
    if hit is None:
        out = _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored",
                   "--ignore-submodules=none").stdout.decode("utf-8", "surrogateescape")
        hit = _STATUS_CACHE[key] = [rec for rec in out.split("\0") if rec]
        _STAT_CACHE[key] = _status_fingerprint(repo, hit)
    return hit


_STAT_CACHE: dict = {}


def _status_fingerprint(repo, recs):
    """{path: (mtime_ns, size)} of every status entry, read with lstat (no spawn). A tracked file that was
    already dirty and is edited AGAIN after the proof keeps its status line (` M x`) but not its mtime/size
    (Prism 1717131e9d0a); the pre-rmtree re-check compares this alongside the records."""
    out = {}
    for rec in recs:
        rel = rec[3:].rstrip("/")
        try:
            st = os.lstat(os.path.join(repo, rel))
            out[rel] = (st.st_mtime_ns, st.st_size)
        except OSError:
            out[rel] = None
    return out


def _residue_only(repo):
    """True when `repo` is dirty ONLY with untracked residue: no tracked change, no other untracked
    entry, no nested repository under a residue dir, no skip-worktree / assume-unchanged flag (status
    cannot see edits behind those). A tracked change is a non-`??`/`!!` record and fails the all()."""
    recs = _status_records(repo)
    if not (recs and all(rec[:2] in ("??", "!!") and _is_residue(rec[3:]) for rec in recs)):
        return False
    flags = _git(repo, "ls-files", "-v", "-z").stdout.decode("utf-8", "surrogateescape")
    if any(rec[:1] == "S" or rec[:1].islower() for rec in flags.split("\0") if len(rec) > 2):
        return False
    seen = {}
    return not any(_holds_repo(Path(repo) / rec[3:], seen) for rec in recs)


def _residue_nested_repo(repo):
    """The first untracked/ignored residue path of `repo` that holds a nested repository, or None.
    `_repos` prunes residue dirs, so such a repository is in no capture; reclamation must refuse
    (Prism 324b848c219b)."""
    seen = {}
    return next((rec[3:] for rec in _status_records(repo) if rec[:2] in ("??", "!!")
                 and _is_residue(rec[3:]) and _holds_repo(Path(repo) / rec[3:], seen)), None)

# Hard ceiling on directories inspected by one enumeration. A gate that cannot
# finish must SAY so rather than hang: unbounded, this walk visited 850,853
# directories in 227 s on an idle disk for a `dir` workspace rooted at the
# fleet home, and `kanban_complete` died at its 420 s tool ceiling having
# written nothing at all -- no output, no error, no terminal state (t_6c46905a,
# faulthandler caught it inside `is_symlink` under `os.walk`).
#
# 50,000 is ~6.7 s measured on that tree and leaves >2x headroom over the
# largest real workspace on the board (21,877 directories).
DEFAULT_WALK_BUDGET_ENTRIES = 50_000


def _walk_budget():
    """Entry ceiling for one enumeration; invalid env values fall back silently."""
    raw = os.environ.get("HERMES_KANBAN_SURVIVOR_WALK_BUDGET", "").strip()
    if raw:
        try:
            parsed = int(raw)
        except ValueError:
            parsed = 0
        if parsed > 0:
            return parsed
    return DEFAULT_WALK_BUDGET_ENTRIES


def _over_budget(what, workspace, visited, budget):
    """The refusal for a tree too large to enumerate, naming count and path.

    Fail-closed and LEGIBLE: the count and the path are what tell an operator
    which tree to point the workspace at instead, and neither is
    credential-bearing, so both are safe to persist as ``held_reason``.
    """
    return SurvivorUnavailable(
        f"survivor_unavailable: {what} exceeded the {budget} directory budget after "
        f"{visited} entries under {workspace} -- the workspace is too large to "
        "enumerate; point the card at the specific repository or worktree instead of "
        "a whole home directory, or raise HERMES_KANBAN_SURVIVOR_WALK_BUDGET"
    )


def _subdirs(here):
    """Immediate non-symlink subdirectory names, and whether ``.git`` is present.

    ``os.scandir`` answers "is this a directory" and "is this a symlink" from
    the dirent the readdir already returned, so the per-child ``is_symlink()``
    stat the previous ``os.walk`` form issued -- 853,413 of them on the fleet
    home -- is not paid at all.

    An unreadable directory (EACCES/EPERM) cannot hold a repo the worker could
    have written to, so skipping it loses no survivor. Raising took down every
    dispatch tick for a `dir` workspace rooted at a real home (2026-09-20:
    `var/skills-portal/caddy`, root-owned 0700, made the whole default board
    unspawnable). Anything else is still fatal.
    """
    try:
        with os.scandir(here) as it:
            entries = list(it)
    except PermissionError as exc:
        log.warning("kanban survivor: skipping unreadable dir %s (%s)", here, exc.strerror)
        return [], False
    names = set()
    children = []
    for entry in entries:
        if entry.name == ".git" and not _git_marker(entry):
            continue  # not a repository: nothing below it can hold commits
        names.add(entry.name)
        if entry.name in (".git", *_DERIVED_DIRS):
            continue
        try:
            if entry.is_dir(follow_symlinks=False):
                children.append(Path(entry.path))
        except OSError:
            continue
    return children, ".git" in names


def _git_marker(entry):
    """True when a ``.git`` entry can belong to a repository: a directory, or a
    file whose first line is ``gitdir:`` (linked worktree, modern submodule).

    Any other ``.git`` FILE is one git itself refuses ("fatal: invalid gitfile
    format", exit 128), so there are no objects behind it and no work to lose.
    uv writes exactly that, an EMPTY ``.git`` file, into its sdist cache
    (``<cache>/uv/sdists-v9/.git``) to stop git discovery climbing out of a
    build; a worker whose cache lived in its scratch workspace made every
    completion of t_887a97b3 hold with "git remote failed (rc=128)".
    Unreadable files stay repositories (fail closed).
    """
    try:
        if entry.is_dir(follow_symlinks=False):
            return True
    except OSError:
        return True
    return _gitfile_or_unreadable(entry.path)


def _walk(workspace, prune=None):
    """Directories under ``workspace``, pruned and bounded; depth-first.

    Yields ``(path, is_repo)``. Raises :class:`SurvivorUnavailable` rather than
    running forever when the tree exceeds the entry budget. ``prune`` (see
    :class:`_ForeignNested`) drops subtrees owned by ANOTHER card.
    """
    budget = _walk_budget()
    visited = 0
    stack = [Path(workspace)]
    while stack:
        here = stack.pop()
        visited += 1
        if visited > budget:
            raise _over_budget("repository enumeration", workspace, visited, budget)
        children, is_repo = _subdirs(here)
        yield here, is_repo
        stack.extend(c for c in children if not (prune and prune(c)))


def _dangling_gitfile(path):
    """True when ``path/.git`` is a gitfile whose ``gitdir:`` target is absent.

    Git stops its upward discovery at the FIRST ``.git`` it meets, so a
    dangling gitfile there means no repository encloses anything below it:
    there are no objects anywhere that could hold a survivor. This is the
    deliberate tripwire shape (``kanban/workspaces/.git`` -> ``/nonexistent``,
    incident t_82a5c853) that keeps scratch-workspace git off the live repo.
    A ``.git`` DIRECTORY, or a gitfile whose target exists, is a repository
    that may hold work, and stays fail-closed.
    """
    target = _gitfile_target(path)
    if target is None:
        return False
    try:
        return not target.exists()
    except OSError:
        return False


def _gitfile_target(path):
    """The ``gitdir:`` target named by ``path/.git`` when it is a gitfile, else None."""
    marker = path / ".git"
    try:
        if not marker.is_file():
            return None
        first = marker.read_text(encoding="utf-8-sig", errors="replace").splitlines()[:1]
    except OSError:
        return None
    if not first or not first[0].startswith("gitdir:"):
        return None
    target = Path(first[0][len("gitdir:"):].strip())
    return target if target.is_absolute() else path / target


def _explain_dead_worktree_stub(repo, key, bases=()):
    """Re-raise a failed capture on a dead linked-worktree stub with a remedy.

    A linked worktree whose admin dir (``<main>/.git/worktrees/<name>``) was
    removed keeps its ``.git`` gitfile, so ``_repos`` still counts it, and the
    first git call in ``_capture`` exits 128. That surfaced as the bare
    "survivor_unavailable: git remote failed (rc=128)" -- no path, no cause
    (t_c41effce, measured on t_2df0cc1d's ``baseline/``).

    The stub has no index and no HEAD left, so git cannot say what in it is
    new; that is why this stays a refusal rather than a skip. The worktree
    ``repair`` verb exits 1 on it ("does not reference a repository") and the
    ``prune`` verb cannot recreate the admin dir (and is fleet-guarded), so the
    only working remedy is a MOVE after a check. Returns (raising nothing) for
    any other shape.
    """
    target = _gitfile_target(repo)
    try:
        # Only a LINKED WORKTREE admin dir (``.../.git/worktrees/<name>``) is a
        # worktree stub; a submodule gitfile points under ``.git/modules/``.
        if target is None or target.parent.name != "worktrees" or target.exists():
            return
    except OSError:
        return
    where = "." if key == "." else f"./{key}"
    common = target.parent.parent if target.parent.name == "worktrees" else None
    main = common.parent if common is not None and common.name == ".git" else common
    owner = f"linked worktree of {_ext.redact(str(main))}" if main else "linked worktree"
    remedy = (f"git has no index or HEAD for it, so compare its files against "
              f"{_ext.redact(str(main)) if main else 'the repository it was checked out from'}; "
              f"if nothing in it is unique, MOVE {where} out of the workspace (never delete it) "
              "and retry")
    if key in bases:
        # Same second gate as `_explain_broken_object_store`: a repo recorded
        # at dispatch that is no longer present refuses again with "recorded
        # repository missing", so the remedy has to name both steps.
        remedy += (f" -- {where} was recorded at dispatch, so the retry must PAIR the move "
                   "with --survivor-pr <owner/repo#N> or --survivor-ref <repo-url>#<sha> "
                   "or it will refuse again with 'recorded repository missing'")
    log.warning("kanban survivor: dead linked worktree stub %s -> %s",
                _ext.redact(str(repo)), _ext.redact(str(target)))
    raise SurvivorUnavailable(
        f"survivor_unavailable: {where} is a dead linked worktree stub ({owner}): its .git "
        f"points at {_ext.redact(str(target))}, which no longer exists, and no commit on a "
        f"durable remote holds its files. {remedy}."
    )


_STUB_HISTORY_DEPTH = 2000


def _dead_stub_survivor(repo, workspace, dispatch_sha=None):
    """A remote ref for a dead linked-worktree stub whose files are all published.

    The stub has no index and no HEAD, but its main repository's object store
    (the common dir its gitfile names) usually survives, and so do that repo's
    remotes. Hash the stub's files into a THROWAWAY object store borrowing the
    common one (nothing is written to the main repository) and look for a
    commit with exactly that tree among the newest ``_STUB_HISTORY_DEPTH``
    commits reachable from: the dispatch commit recorded for this key, the main
    repository's HEAD and every local/remote-tracking ref, and every head the
    durable remotes advertise. A match counts only when that
    commit is contained in a durable remote's advertised heads -- the same
    `_remote_survivor` test an intact clean checkout must pass -- so the stub
    carries nothing a remote does not already hold (t_59223001).

    Returns the ref dict (``matched_by: "tree"``) or None: a live repository,
    an unreadable main repository, or no published tree match. None keeps the
    fail-closed HOLD, which ``_explain_dead_worktree_stub`` then names.
    """
    target = _gitfile_target(repo)
    try:
        if target is None or target.exists() or target.parent.name != "worktrees":
            return None
        common = target.parent.parent
        if not common.is_dir():
            return None
    except OSError:
        return None
    # Remote URLs (and local `origin` paths) resolve against the checkout, so
    # ask the main worktree when there is one; a bare common dir answers itself.
    main = common.parent if common.name == ".git" and (common.parent / ".git").is_dir() else common
    try:
        published = list(_published_refs(main, workspace, {}))
        if not published:
            return None
        listed = _git(main, "for-each-ref", "--format=%(objectname)", "refs/heads", "refs/remotes",
                      check=False).stdout.decode().split()
        head = _git(main, "rev-parse", "--verify", "-q", "HEAD", check=False).stdout.decode().split()
        shas = sorted({*(ref["sha"] for ref in published), *listed, *head,
                       *([dispatch_sha] if dispatch_sha else [])})
        present = _present_commits(main, shas)
        if not present:
            return None
        # Not only the tips: the stub was usually cut from a commit its branch
        # has since moved past (fork/main advanced), so walk a bounded window
        # of recent history below them.
        trees = _git(main, "log", f"--max-count={_STUB_HISTORY_DEPTH}", "--format=%H %T", "--stdin",
                     check=False, input="".join(f"{sha}\n" for sha in present).encode())
        if trees.returncode:
            return None
        with tempfile.TemporaryDirectory(prefix="kanban-dead-stub-") as scratch:
            objects = Path(scratch) / "objects"
            objects.mkdir()
            env = dict(os.environ, GIT_DIR=str(common), GIT_WORK_TREE=str(repo),
                       GIT_INDEX_FILE=str(Path(scratch) / "index"),
                       GIT_OBJECT_DIRECTORY=str(objects),
                       GIT_ALTERNATE_OBJECT_DIRECTORIES=str(common / "objects"))
            env.pop("GIT_COMMON_DIR", None)
            added = _git(repo, "add", "-A", "--", ".", env=env, check=False, timeout=120)
            if added.returncode:
                return None
            written = _git(repo, "write-tree", env=env, check=False)
            if written.returncode:
                return None
            tree = written.stdout.decode().strip()
    except (OSError, subprocess.TimeoutExpired, SurvivorUnavailable):
        return None
    for line in trees.stdout.decode().splitlines():
        sha, _, commit_tree = line.partition(" ")
        if commit_tree != tree:
            continue
        ref = _remote_survivor(main, sha, published)
        if ref:
            log.warning("kanban survivor: dead linked worktree stub %s matches published %s/%s@%s",
                        _ext.redact(str(repo)), ref["remote"], ref["branch"], sha)
            return dict(ref, matched_by="tree", dead_worktree_stub=_ext.redact(str(target)))
    return None


def _repos(workspace, prune=None):
    """Find repos created inside scratch, including linked worktrees; no symlinks."""
    return _with_enclosing(workspace, [here for here, is_repo in _walk(workspace, prune) if is_repo])


def _covering_repos(workspace, claims, bases):
    """Repositories that hold the card's claimed paths or its recorded bases.

    Found without walking: each claim is followed DOWN from ``workspace`` one
    component at a time, never through a symlink or a derived directory (the
    same rules as :func:`_walk`), and every repository on that path counts --
    so a claim inside a repo nested in the root yields both, and the nested
    refusal in :func:`preserve` fires exactly as it would after a full walk.
    """
    found = []
    targets = [Path(os.path.normpath(workspace / key)) for key in bases]
    for claim in [*claims, *targets]:
        try:
            parts = claim.relative_to(workspace).parts
        except ValueError:
            continue
        here = workspace
        for part in parts:
            here = here / part
            if part in (".git", *_DERIVED_DIRS) or here.is_symlink() or not here.is_dir():
                break
            if _is_repo_on_disk(here) and here not in found:
                found.append(here)
    return found


def _dir_repos(workspace, foreign, bases):
    """``_repos`` for the completion pass of a shared ``dir`` workspace.

    A ``dir`` workspace rooted at a shared home cannot be enumerated inside the
    budget even after :class:`_ForeignNested` prunes every other card's
    subtree (t_67f7a89c: ``~/.hermes`` walked 94,906 directories in 60 s cold
    after pruning 1,627 foreign ones, and found ONE repository -- the root).
    On that pass only, running out of budget is not a refusal: the result is
    what the walk found before stopping, plus every repository covering the
    card's own ``changed_files`` and recorded ``bases``, plus the root.

    Fail-closed on the card's own work is kept: a claimed path's repository is
    always captured (and a nested one still refuses), and Git's registered
    worktrees/submodules were already checked in full before this runs. What
    is given up is an unclaimed, unregistered hand clone beyond the budget --
    and this pass never deletes a ``dir`` workspace (the verified-survivor
    branch of :func:`preserve` already skips discovery entirely for the same
    reason). The ``cleanup=True`` pass keeps the strict walk.
    """
    found = []
    try:
        for here, is_repo in _walk(workspace, foreign.prune):
            if is_repo:
                found.append(here)
    except SurvivorUnavailable as exc:
        log.warning("kanban survivor: %s scoping dir enumeration to claimed repositories: %s",
                    foreign.own, exc)
        if (workspace / ".git").exists() and workspace not in found:
            found.insert(0, workspace)
        found.extend(r for r in _covering_repos(workspace, foreign.claimed, bases) if r not in found)
    return _with_enclosing(workspace, found)


def _with_enclosing(workspace, found):
    """Add ``workspace`` itself when an enclosing repository tracks files in it."""
    enclosing = next((p for p in (workspace, *workspace.parents) if (p / ".git").exists()), None)
    if workspace not in found and enclosing is not None:
        # Probe before inspecting: a scratch workspace under the tripwire
        # gitfile makes every git call exit 128 "not a git repository", and
        # that means NO enclosing repository -- not an unreadable one. Only
        # the structural dangling-gitfile shape is excused; anything else
        # that fails the probe still raises below.
        probe = _git(workspace, "rev-parse", "--show-toplevel", check=False)
        if probe.returncode and _dangling_gitfile(enclosing):
            return found
        tracked = _git(workspace, "ls-files", "--", ".")
        if tracked.returncode == 0 and tracked.stdout:
            found.insert(0, workspace)
    return found


def _is_repo_on_disk(path):
    """A registry entry is proof only if the path is a repository ON DISK.

    THE discriminator for both registry sources. Git's registries record what
    git *knows about*, not what is *present*, and both of them lie in the same
    direction:

      * a `160000` gitlink stays in the index of a linked worktree even though
        `git worktree add` does NOT check submodules out -- the path on disk is
        an empty directory (measured: `~/.hermes/.worktrees/t_01322a3f` carries
        18 gitlinks, 0 of them materialised);
      * `git worktree list` keeps listing a worktree whose directory was
        deleted but never pruned -- which is exactly what a failed
        `git worktree remove` leaves behind.

    Trusting either unfiltered made `preserve()` refuse on a repository that is
    not there, and the raise precedes every survivor-consulting branch, so not
    even `--survivor-unbound` could reach it: 26/28 `~/.hermes/.worktrees/t_*`
    and 49/50 `ace-media-homelab/.worktrees/t_*` cards were fail-closed HELD
    where they complete on main.

    `.git` may be a directory (clone, checked-out submodule) or a file (linked
    worktree, modern submodule), so `exists()` is the right test and costs one
    stat per registry hit -- 0.07-0.12 s over the whole fleet home.
    """
    try:
        return (path / ".git").exists()
    except OSError:
        return False


_TASK_ID_RE = re.compile(r"(?<![0-9a-z])t_[0-9a-f]{8}(?![0-9a-f])")


class _ForeignNested:
    """Ownership filter for nested repos inside a SHARED ``dir`` workspace.

    A ``dir`` workspace rooted at a shared tree (``~/.hermes``) contains other
    cards' checkouts -- argus review worktrees under
    ``.worktrees/argus/<task>-r2``, scratch workspaces under
    ``kanban/workspaces/<task>`` -- and ``_registered_nested`` refused on the
    first one it met, so every card with that workspace was HELD for a repo it
    never touched (t_10e7c7ad: 5 cards on 2026-09-25, all
    ``.worktrees/argus/t_0c1ebbae-r2``).

    A directory is FOREIGN when, and only when, positive evidence names a
    different owner:

      * it is another task's recorded ``workspace_path``;
      * its name carries another task's id (``t_<8 hex>``) and not this one's;
      * it is ``.worktrees/<profile>`` for a profile other than this card's
        assignee that has worked this board (a profile's review area);
      * it is a repository whose ``.git`` was created BEFORE this card was
        (the card cannot have made it). Birth time where the OS records it,
        else ctime -- which is never earlier than birth, so the fallback can
        only under-skip.

    A path that holds (or lies inside) one of the card's own ``changed_files``
    is never foreign: the card claimed work there, so it is scanned and fails
    closed as before. So is anything with no evidence either way -- a clone
    made after the card was created, a worktree called ``nested``.

    Only :func:`preserve` on the completion pass (``cleanup=False``) of a
    ``dir`` workspace uses this. That pass never deletes the directory (a
    shared dir is never removed at completion), so skipping another card's
    subtree cannot hand its bytes to a reaper; the ``cleanup=True`` pass
    stays strict.
    """

    def __init__(self, conn, task, workspace, changed=()):
        self.own = task.id
        self.workspace = workspace
        self.created_at = task.created_at
        self.claimed = []
        for name in changed:
            try:
                claim = Path(name) if Path(name).is_absolute() else workspace / name
                self.claimed.append(Path(os.path.normpath(claim)))
            except (TypeError, ValueError):
                continue
        self.skipped = {}
        self.others = {}
        for tid, path in conn.execute(
            "SELECT id, workspace_path FROM tasks WHERE workspace_path IS NOT NULL AND id != ?",
            (task.id,),
        ):
            try:
                resolved = Path(path).resolve()
            except (OSError, ValueError):
                continue
            if resolved != workspace and resolved.is_relative_to(workspace):
                self.others[resolved] = tid
        self.profiles = {a for (a,) in conn.execute(
            "SELECT DISTINCT assignee FROM tasks WHERE assignee IS NOT NULL")} - {task.assignee}

    def _owner(self, path):
        """Foreign owner of ``path`` alone (ancestors not consulted), or None."""
        ids = set(_TASK_ID_RE.findall(path.name))
        if self.own in ids or any(c.is_relative_to(path) for c in self.claimed):
            return None
        if path in self.others:
            return f"task {self.others[path]}"
        if ids:
            return f"task {sorted(ids)[0]}"
        if path.parent.name == ".worktrees" and path.name in self.profiles:
            return f"profile {path.name}"
        if self.created_at:
            try:
                st = (path / ".git").stat()
            except OSError:
                return None
            born = getattr(st, "st_birthtime", None) or st.st_ctime
            if born < self.created_at:
                return "a repository that predates the card"
        return None

    def _note(self, path, owner):
        if path not in self.skipped:
            self.skipped[path] = owner
            log.info("kanban survivor: %s skips %s (owned by %s)", self.own, path, owner)
        return True

    def prune(self, path):
        """Walk filter: True drops ``path``'s subtree. Ancestors already vetted."""
        owner = self._owner(path)
        return self._note(path, owner) if owner else False

    def foreign(self, path):
        """True when ``path`` or any ancestor below the workspace is foreign."""
        try:
            parts = path.relative_to(self.workspace).parts
        except ValueError:
            return False
        here = self.workspace
        for part in parts:
            here = here / part
            if self.own in _TASK_ID_RE.findall(part) or \
                    any(c.is_relative_to(here) for c in self.claimed):
                return False
            owner = self._owner(here)
            if owner:
                self._note(path, owner)
                return True
        return False


def _registered_nested(workspace):
    """Nested repos Git ALREADY knows about, without walking the filesystem.

    Git's own registries answer this in O(refs): `worktree list` enumerates
    every linked worktree of the repo at ``workspace``, and a `160000` index
    entry is a gitlink (a submodule). Both are read from metadata, so the cost
    does not scale with the tree -- measured 1.2 s and 0.05 s on the fleet home,
    against 227 s for the walk that finds the same thing. The registry path is
    the arm that satisfies the card's <10 s acceptance bar; re-measured after
    review at 2.34 s cold / 0.10--0.14 s warm. The bounded fallback remains
    disk-contention sensitive (21.47--23.14 s in the same measurement), but it
    terminates with a named refusal instead of hanging silently.

    Every hit is confirmed present via :func:`_is_repo_on_disk` before it is
    returned; see there for why a bare registry entry is not proof.

    A worktree registered UNDER the workspace's own git storage (``.git`` or
    the resolved ``--git-common-dir``) is not nested content: it is part of
    git's metadata, never of the tree, and the walk never descends there
    either. ``home-autocommit`` keeps one at
    ``.git/autocommit/main-gate-worktree``; counting it refused every
    hermes-home ``--survivor-pr`` close (t_5a20f492).

    Used ONLY as a positive: a path Git lists AND that is a repository on disk
    really is a nested repository, so finding one is proof. The converse does
    not hold and must not be inferred -- a repo a worker cloned by hand is in
    neither registry (measured: these two registries account for 47 of the 813
    repositories recorded for t_f5ebd9db), which is why this supplements the
    walk's refusal rather than replacing the walk.
    """
    if not (workspace / ".git").exists():
        return []
    nested = []
    storage = [(workspace / ".git").resolve()]
    common = _git(workspace, "rev-parse", "--git-common-dir", check=False)
    if common.returncode == 0 and common.stdout.strip():
        try:
            storage.append((workspace / os.fsdecode(common.stdout.strip())).resolve())
        except OSError:
            pass
    storage = [git_dir for git_dir in storage
               if git_dir != workspace and git_dir.is_relative_to(workspace)]
    listing = _git(workspace, "worktree", "list", "--porcelain", check=False)
    if listing.returncode == 0:
        for line in listing.stdout.decode("utf-8", "replace").splitlines():
            if not line.startswith("worktree "):
                continue
            try:
                path = Path(line[len("worktree "):]).resolve()
            except OSError:
                continue
            if any(path.is_relative_to(git_dir) for git_dir in storage):
                continue
            if path != workspace and path.is_relative_to(workspace) and _is_repo_on_disk(path):
                nested.append(path)
    index = _git(workspace, "ls-files", "--stage", check=False)
    if index.returncode == 0:
        for line in index.stdout.decode("utf-8", "replace").splitlines():
            meta, _, path = line.partition("\t")
            if meta.split(" ", 1)[0] == "160000" and path and _is_repo_on_disk(workspace / path):
                nested.append(workspace / path)
    return nested


def _pinned_submodule(path, parent):
    """The pinned sha when ``path`` is a checked-out submodule holding no bytes of its own.

    The parent's index pins a ``160000`` gitlink at ``path``; the submodule's
    HEAD is exactly that sha; a remote-tracking ref in the submodule holds it
    (or FETCH_HEAD shows a configured remote served it by sha);
    and ``status --ignored`` shows nothing. Such a checkout carries no working
    bytes the parent's survivor does not name (t_adf672fb: t_327d1c1b's ``sat/``
    clone with an initialised ``esp-libopus`` was refused ahead of every
    survivor branch). Whether the remote still RETAINS the commit is a separate
    question, answered by :func:`_unretained_pins`. Any failed or ambiguous
    probe answers None -- the nested refusal stands.
    """
    try:
        rel = path.relative_to(parent).as_posix()
        entry = _git(parent, "ls-files", "--stage", "--", rel, check=False)
        lines = entry.stdout.decode("utf-8", "replace").splitlines()
        if entry.returncode or len(lines) != 1:
            return None
        meta, _, listed = lines[0].partition("\t")
        fields = meta.split()
        if listed != rel or len(fields) < 2 or fields[0] != "160000":
            return None
        head = _git(path, "rev-parse", "--verify", "HEAD", check=False)
        if head.returncode or head.stdout.decode().strip() != fields[1]:
            return None
        status = _git(path, "status", "--porcelain", "--ignored", "--untracked-files=all",
                      check=False)
        if status.returncode or status.stdout:
            return None
        held = _git(path, "for-each-ref", "--contains", fields[1], "--format=%(refname)",
                    "refs/remotes", check=False)
        if held.returncode == 0 and held.stdout.strip():
            return fields[1]
        return fields[1] if _fetched_from_remote(path, fields[1]) else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _url_key(url):
    url = url.strip().rstrip("/")
    return url[:-4] if url.endswith(".git") else url


def _fetched_from_remote(path, sha):
    """True when FETCH_HEAD shows a configured remote served a tip holding ``sha``.

    ``git submodule update`` fetches a pinned commit BY SHA when no branch of
    the submodule's remote contains it (a fork whose gitlink names an upstream
    merge GitHub serves from the fork network). No remote-tracking ref is
    written then; FETCH_HEAD is the record that the remote answered for the sha
    (t_0b0f392d: house-voice ``deps/libpeer`` at 9319aa4 held 5 cards).
    """
    head = _git(path, "rev-parse", "--path-format=absolute", "--git-path", "FETCH_HEAD", check=False)
    if head.returncode:
        return False
    fetch_head = Path(head.stdout.decode().strip())
    if not fetch_head.is_file():
        return False
    urls = _git(path, "config", "--get-regexp", r"^remote\..*\.url$", check=False)
    remotes = {_url_key(line.split(" ", 1)[1])
               for line in urls.stdout.decode("utf-8", "replace").splitlines() if " " in line}
    for line in fetch_head.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        tip, _, rest = line.partition("\t")
        source = _fetch_head_source(rest.partition("\t")[2])
        if not source or _url_key(source) not in remotes:
            continue
        if _git(path, "merge-base", "--is-ancestor", sha, tip, check=False).returncode == 0:
            return True
    return False


#: The note column of a FETCH_HEAD line: ``[branch |tag |remote-tracking branch ]'<name>' of <url>``,
#: or the bare ``<url>`` when HEAD was fetched. A ref name or sha holds no space or quote, so the
#: delimiter is the first `` of `` after the quoted name -- never one inside the url
#: (``/repos/copy of lib``, Prism P1 590a301d on hermes-agent#1751).
_FETCH_NOTE = re.compile(r"(?:(?:branch|tag|remote-tracking branch) )?'[^' ]+' of (?P<url>.+)")


def _fetch_head_source(note):
    """The url a FETCH_HEAD note records, or '' for an empty note."""
    match = _FETCH_NOTE.fullmatch(note)
    return match["url"] if match else note


def _drop_pinned_submodules(repos, parent_of, pins=None):
    """``repos`` minus clean pinned submodules of their nearest enclosing repo.

    ``pins``, when given, collects ``{submodule path: pinned sha}`` for every
    submodule dropped, so the caller can make sure each commit survives.
    """
    kept = []
    for repo in repos:
        parent = parent_of(repo)
        sha = _pinned_submodule(repo, parent) if parent is not None else None
        if sha is None:
            kept.append(repo)
        elif pins is not None:
            pins[repo] = sha
    return kept


def _unretained_pins(pins, workspace):
    """``{path: sha}`` for the pins no head a durable remote advertises NOW contains.

    FETCH_HEAD (and a local remote-tracking ref) prove only that the remote once
    served the commit. A pin no live head holds is garbage-collectable on the
    remote, and the parent's gitlink retains nothing in the submodule's
    repository, so dropping it from the survivor would lose it once the checkout
    goes (Prism P1 048708e2 on hermes-agent#1751). Same test every top-level
    repository's clean HEAD passes: :func:`_remote_survivor` over ``ls-remote``.
    """
    return {path: sha for path, sha in pins.items()
            if not _remote_survivor(path, sha, list(_published_refs(path, workspace)))}


def _pin_bundle(path, workspace):
    """A bundle of the submodule's HEAD (== its pin) minus what the remote's live heads hold."""
    published = list(_published_refs(path, workspace))
    present = _present_commits(path, sorted({ref["sha"] for ref in published}))
    with tempfile.TemporaryDirectory(prefix="kanban-pin-") as tmp:
        bundle = Path(tmp) / "pin.bundle"
        # Named tip HEAD, not the bare sha: a bundle records refs, and the
        # recoverer fetches `HEAD` out of it.
        _git(path, "bundle", "create", str(bundle), "HEAD", "--stdin",
             input=b"".join(f"^{other}\n".encode() for other in present))
        return bundle.read_bytes()


def _state(conn, task_id):
    row = conn.execute(
        "SELECT bases, held_reason, survivor FROM task_workspace_survivors WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    return (json.loads(row[0]), row[1], json.loads(row[2]) if row[2] else None) if row else ({}, None, None)


def _no_repository_recorded(conn, task_id):
    """True only for a well-formed row whose ``bases`` is exactly ``{}`` (or no row).

    Never raises: a malformed row (bad JSON, a non-dict baseline such as ``null``
    or ``[]``) returns False, so the caller falls through to ``preserve()`` and
    its specific repair hold (Prism 02122c7c3003, t_e3b062bf).
    """
    row = conn.execute(
        "SELECT bases, survivor FROM task_workspace_survivors WHERE task_id = ?", (task_id,),
    ).fetchone()
    if row is None:
        return True
    try:
        bases = json.loads(row[0])
        if row[1]:
            json.loads(row[1])
    except (TypeError, ValueError):
        return False
    return isinstance(bases, dict) and not bases


def record_baseline(conn, task_id, workspace, *, run_id=None):
    """Record once, before dispatch; retries must not reset the task's base.

    ``run_id``: write only while that run still owns the card (same transaction), else raise
    ``ClaimLost`` (Prism c08a3c9d1616, t_89e3e083): a successor run must not inherit this launch's base.
    """
    from hermes_cli.kanban_delegations_board import conn_is_delegations

    if conn_is_delegations(conn):
        return  # a background unit's dir is the session's cwd: not its output, never captured
    if conn.execute("SELECT 1 FROM task_workspace_survivors WHERE task_id = ?", (task_id,)).fetchone():
        return
    bases, held, survivor = _state(conn, task_id)
    workspace = Path(workspace)
    try:
        discovered = _repos(workspace)
    except SurvivorUnavailable as exc:
        # This runs at dispatch, before the worker exists. A refusal here would
        # make the card UNSPAWNABLE -- the same failure mode the EACCES skip
        # exists to avoid (2026-09-20, `var/skills-portal/caddy`). An empty
        # `bases` is the honest record for a tree we could not enumerate, and it
        # costs no survivor: `preserve` re-enumerates at completion under the
        # same budget and fails closed there, where there is a run to hold.
        log.warning("kanban survivor: baseline skipped for %s: %s", task_id, exc)
        discovered = []
    for repo in discovered:
        key = str(repo.relative_to(workspace))
        if key not in bases:
            head = _git(repo, "rev-parse", "--verify", "HEAD", check=False)
            bases[key] = head.stdout.decode().strip() if head.returncode == 0 else None
        _warn_borrowed_from_workspace(repo, key, workspace)
    with kb.write_txn(conn):
        if run_id is not None and conn.execute(
            "SELECT 1 FROM tasks WHERE id = ? AND status = 'running' AND current_run_id = ?",
            (task_id, int(run_id)),
        ).fetchone() is None:
            raise kb.ClaimLost(f"{task_id}: run {run_id} no longer owns the card")
        conn.execute(
            "INSERT INTO task_workspace_survivors(task_id, bases) VALUES (?, ?) "
            "ON CONFLICT(task_id) DO NOTHING",
            (task_id, json.dumps(bases)),
        )


def _attachment_dir(conn, task_id):
    # The connection, not the process-global current board, owns the survivor.
    db = next(Path(r[2]) for r in conn.execute("PRAGMA database_list") if r[1] == "main" and r[2])
    if db.parent == kb.kanban_home():
        return db.parent / "kanban" / "attachments" / task_id
    return db.parent / "attachments" / task_id


def _write_patch(path, data):
    """Atomic, fsynced publication. Keep prior versions rather than overwrite work."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.read_bytes() == data:
            return path
        digest = hashlib.sha256(data).hexdigest()
        path = path.with_name(f"{path.stem}-{digest}{path.suffix}")
        if path.exists() and path.read_bytes() == data:
            return path
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
    try:
        try:
            os.link(temp, path)
        except FileExistsError:
            # Another completion won publication; never overwrite its survivor.
            return _write_patch(path, data)
        if os.name != "nt":
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        if path.read_bytes() != data:
            raise OSError("patch verification failed")
        return path
    finally:
        temp.unlink(missing_ok=True)


def _temporary_roots():
    return [Path(tempfile.gettempdir()), Path("/tmp"), Path("/var/tmp")]


def _excluded_roots(workspace):
    """Roots a repo must NOT live under to count as durable/canonical."""
    # Never the fail-closed resolver: a worker spawned before
    # kanban.workspaces_root changed carries a stale pin, and raising here
    # turned every in-flight completion into survivor_unavailable (HELD).
    return [workspace, *kb.workspace_root_candidates(), kb.kanban_home() / "kanban" / "workspaces",
            kb.kanban_home() / "kanban" / "boards", *_temporary_roots()]


def _independent_storage(repo, workspace):
    """Require local ref authority to retain its Git storage after disposal.

    Gitfiles and linked worktrees are fine when BOTH their private and common
    directories are durable. Reject alternates and internal storage symlinks
    conservatively: proving a checkout path alone says nothing about the objects
    it borrows. Ordinary hardlinked clones remain independent on unlink.
    """
    if any(os.environ.get(key) for key in (
        "GIT_DIR", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    )):
        return False
    try:
        excluded = [root.resolve() for root in _excluded_roots(workspace)]

        def durable(path):
            return not any(path.resolve(strict=True).is_relative_to(root) for root in excluded)

        if not durable(repo):
            return False
        config = _git(repo, "config", "--null", "--get-regexp",
                      r"^(extensions\.partialclone|remote\..*\.promisor)$", check=False)
        if config.returncode not in (0, 1):
            return False
        for field in config.stdout.split(b"\0"):
            key, _, value = field.partition(b"\n")
            if key.lower() == b"extensions.partialclone" and value:
                return False
            if key.lower().endswith(b".promisor") and value.lower() in (b"true", b"yes", b"on", b"1"):
                return False
        directories = set()
        result = _git(repo, "rev-parse", "--path-format=absolute", "--git-dir",
                      "--git-common-dir", "--git-path", "objects", check=False)
        paths = result.stdout.splitlines()
        if result.returncode or len(paths) != 3:
            return False
        for raw in paths:
            path = Path(os.fsdecode(raw).strip())
            if not path.is_dir() or not durable(path):
                return False
            directories.add(path.resolve(strict=True))

        def fail(exc):
            raise exc

        for directory in directories:
            for root, dirs, files in os.walk(directory, followlinks=False, onerror=fail):
                for name in dirs + files:
                    path = Path(root) / name
                    if path.is_symlink():
                        return False
                    if name.endswith(".promisor"):
                        return False
                    if name in {"alternates", "http-alternates"} and path.is_file() and path.stat().st_size:
                        return False
        complete = _git(
            repo, "rev-list", "--objects", "--missing=print", "HEAD", check=False,
        )
        if complete.returncode or any(
            line.startswith(b"?") for line in complete.stdout.splitlines()
        ):
            return False
        return True
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return False


def _durable_remote(repo, remote, workspace, storage_cache=None):
    # Expand insteadOf aliases, then resolve symlinks before checking scope.
    url = _git(repo, "remote", "get-url", remote).stdout.decode().strip()
    if storage_cache is not None:
        storage_cache[("url", remote)] = url
    parsed = urlsplit(url)
    if parsed.scheme in {"https", "http", "ssh", "git"}:
        return True
    if not parsed.scheme and ":" in url and not url.startswith(("/", ".")):
        return True  # scp-style SSH
    if parsed.scheme not in {"", "file"} or parsed.netloc not in {"", "localhost"}:
        return False
    path = Path(unquote(parsed.path) if parsed.scheme else url).expanduser()
    path = (repo / path).resolve()
    if remote != "origin":
        return False
    if storage_cache is not None:
        if path not in storage_cache:
            storage_cache[path] = _independent_storage(path, workspace)
        return storage_cache[path]
    return _independent_storage(path, workspace)


def _published_refs(repo, workspace, storage_cache=None):
    remotes = _git(repo, "remote").stdout.decode().splitlines()
    if storage_cache is not None:
        storage_cache[("remotes",)] = remotes
    for remote in remotes:
        if not _durable_remote(repo, remote, workspace, storage_cache):
            continue
        timeout = _probe_timeout(30)
        if timeout <= 0:
            # The `preserve()` probe budget is spent: an unlisted remote only
            # loses the cheaper survivor forms, never the captured bytes.
            continue
        try:
            advertised = _git(repo, "ls-remote", "--heads", remote, check=False, timeout=timeout,
                              network=True)
        except subprocess.TimeoutExpired:
            continue
        if advertised.returncode:
            continue
        for line in advertised.stdout.decode().splitlines():
            sha, ref = line.split("\t", 1)
            yield {"remote": remote, "branch": ref.removeprefix("refs/heads/"), "sha": sha}


def _present_commits(repo, shas):
    """The subset of ``shas`` this repository actually holds, in ONE git call.

    Both ref scans below ask git a reachability question per published ref.
    That is fine for a handful of refs and ruinous for a real fork: the
    workspace of card t_a49e8a28 had 5 remotes advertising 7,937 heads, and at
    a measured 90.9 ms per `git` spawn the two scans projected to 721 s and
    718 s -- each one alone past the 420 s tool-call ceiling, which is why the
    `kanban_complete` TOOL timed out three times while the CLI (same DB, same
    code) closed the card in 1.8 s. The cost tracks REMOTE REF COUNT, not
    workspace size: a seeded 39,995-file workspace with one remote completes
    in 1.52 s.

    A sha advertised by a remote need not be in the local object store (the
    measured workspace was missing 1 of 2,917). The per-ref loops pass
    ``check=False`` and simply skip those, so the set-based forms must filter
    them out first or `rev-list` aborts with "fatal: bad object" and takes the
    whole scan with it. This filter is what makes bulk EXACTLY match per-ref,
    not an approximation of it.
    """
    if not shas:
        return []
    probe = _git(
        repo, "cat-file", "--batch-check=%(objectname) %(objecttype)", "--buffer",
        check=False, input=b"".join(f"{sha}\n".encode() for sha in shas),
    )
    if probe.returncode:
        return []
    present = []
    for line in probe.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == "commit":
            present.append(parts[0])
    return present


def _rev_list(repo, head, shas, *args):
    """``git rev-list <args> head ^sha ^sha …`` over a set of refs, in one call.

    The negative revs go on stdin because 7,937 of them overflow ARG_MAX. Note
    that ``--not --stdin`` does NOT negate stdin revs -- measured, it returned
    52,090 (the whole positive union) where the explicit ``^`` form returned 6
    -- so each line is written pre-negated.
    """
    payload = f"{head}\n".encode() + b"".join(f"^{sha}\n".encode() for sha in shas)
    return _git(repo, "rev-list", *args, "--stdin", check=False, input=payload)


def _first_containing(repo, head, candidates):
    """The first ref in ``candidates`` that contains ``head``, in ~log2(N) calls.

    Naming the ref is where the per-ref loop survived its first removal: the
    containment QUESTION was already set-based, but the ANSWER still walked
    `merge-base --is-ancestor` per ref, so a clean workspace parked behind a
    branch tip (HEAD contained in the set but not itself a tip) paid the full
    O(N) cost the card was filed about. Measured on the real board at 5 -> 41
    refs: 24 -> 96 git spawns, slope 2.000/ref, projecting 1,424 s at the real
    workspace's 7,937 refs -- half of it BEFORE the durable write.

    `contained in candidates[:k]` is MONOTONE in k, so the first containing ref
    is a binary search over prefixes using the same `_rev_list ... --count`
    test, not a scan. Order is preserved, so the ref named is bit-for-bit the
    one the per-ref loop named.
    """
    low, high = 0, len(candidates)  # invariant: not contained in [:low]
    while low < high:
        mid = (low + high) // 2
        counted = _rev_list(repo, head, [c["sha"] for c in candidates[:mid + 1]], "--count")
        if counted.returncode == 0 and counted.stdout.strip() == b"0":
            high = mid
        else:
            low = mid + 1
    return candidates[low] if low < len(candidates) else None


def _remote_survivor(repo, head, published):
    # Reachability from a SET is the union of reachability from each member,
    # so "HEAD is contained in some published ref" == "HEAD has no commit that
    # is not in the set". One rev-list answers that for all refs at once
    # (measured 0.04 s vs 721 s projected for the per-ref loop).
    covered = [ref for ref in published if ref["sha"] == head]
    if not covered:
        present = set(_present_commits(repo, sorted({ref["sha"] for ref in published})))
        if not present:
            return None
        # A sha the local store lacks can never contain HEAD; the per-ref loop
        # skipped those via check=False, so dropping them here keeps the same
        # answer AND keeps `rev-list ^<unknown>` from aborting the whole walk.
        candidates = [ref for ref in published if ref["sha"] in present]
        counted = _rev_list(repo, head, [ref["sha"] for ref in candidates], "--count")
        if counted.returncode or counted.stdout.strip() != b"0":
            return None
        ref = _first_containing(repo, head, candidates)
        return dict(ref, head=head) if ref else None
    return dict(covered[0], head=head)


# A rewriting mirror (hermes-home's "isolated remote sync") republishes every
# commit under a NEW sha, so `_remote_survivor` can never match a clone of it and
# the capture falls through to a bundle of a 94 MB home tree, which always
# exceeds KANBAN_ATTACHMENT_MAX_BYTES (2026-09-20, t_e69d693a).
#
# `git patch-id` survives the rewrite, but it is the identity of a commit's
# DIFF, not of its content: two commits on different parents can produce
# byte-identical diffs over different trees, and patch-id normalises whitespace
# away. The live hermes-home mirror demonstrates this on the very pair the fix
# was designed around — 9f25d7cce and e747d18db share a patch-id while their
# trees differ by 58 files. So a patch-id hit is ADVISORY ANNOTATION ONLY and
# never authority to delete a workspace (Apollo ruling, 2026-09-20).
#
# The durable target for a home-clone workspace is the LIVE CANONICAL TREE it
# was cloned from — a local repository outside every kanban/temp root — which is
# covered by the fleet-backup tier. The rewriting mirror is not a faithful copy
# and must not be the bar.
_CONTENT_SCAN_DEPTH = 25
_CONTENT_SCAN_BUDGET = 100


def _canonical_repos(repo, workspace, storage_cache=None):
    """Local repositories this repo's remotes resolve to, outside every disposable root.

    A `file:`/path remote pointing at a live checkout (``~/.hermes``) is the
    canonical tree: it holds the real objects, it is what the workspace was
    cloned from, and it is what the fleet-backup tier covers. Remotes inside a
    kanban workspace, board, or temp root are disposable and never canonical.
    """
    remotes = (storage_cache.get(("remotes",)) if storage_cache is not None else None)
    if remotes is None:
        remotes = _git(repo, "remote").stdout.decode().splitlines()
    for remote in remotes:
        raw = storage_cache.get(("url", remote)) if storage_cache is not None else None
        if raw is None:
            url = _git(repo, "remote", "get-url", remote, check=False)
            if url.returncode:
                continue
            raw = url.stdout.decode().strip()
        parsed = urlsplit(raw)
        if parsed.scheme not in {"", "file"} or parsed.netloc not in {"", "localhost"}:
            continue
        if not parsed.scheme and ":" in raw and not raw.startswith(("/", ".")):
            continue  # scp-style SSH: not a local path
        path = Path(unquote(parsed.path) if parsed.scheme else raw).expanduser()
        try:
            path = (repo / path).resolve(strict=True)
        except OSError:
            continue
        if storage_cache is not None and path in storage_cache:
            independent = storage_cache[path]
        else:
            independent = _independent_storage(path, workspace)
            if storage_cache is not None:
                storage_cache[path] = independent
        if not independent:
            continue
        yield {"remote": remote, "repository_path": str(path)}


def _canonical_survivor(repo, head, workspace, storage_cache=None):
    """Accept ``head`` when a LIVE canonical tree can reach it from its HEAD.

    This is the deletion authority for a home-clone workspace: the commit is not
    only present in a durable local repo, it is on that repo's current line of
    work. Reachability (not sha equality) is the predicate, so the rewriting
    mirror never enters into it.
    """
    for candidate in _canonical_repos(repo, workspace, storage_cache):
        live = Path(candidate["repository_path"])
        if _git(live, "merge-base", "--is-ancestor", head, "HEAD", check=False).returncode == 0:
            return dict(candidate, sha=head, head=head, matched_by="canonical",
                        branch=_git(live, "rev-parse", "--abbrev-ref", "HEAD",
                                    check=False).stdout.decode().strip() or "HEAD")
    return None


def _patch_id(repo, sha, env=None):
    """Content identity of one commit's diff. None when it cannot be computed."""
    diff = _git(repo, "diff-tree", "-p", "--full-index", "--no-ext-diff",
                "--no-textconv", "--no-renames", "--root", sha, env=env, check=False)
    if diff.returncode or not diff.stdout:
        return None
    result = subprocess.run(
        ["git", "-C", os.path.abspath(str(repo)), "patch-id", "--stable"],
        input=diff.stdout, capture_output=True, timeout=30,
        cwd=_ext.neutral_cwd(), env=_git_env(env),
    )
    if result.returncode or not result.stdout.strip():
        return None
    return result.stdout.split()[0].decode()


def _exact_commit_diff(repo, sha):
    """Full blob-identified diff; unlike patch-id this retains whitespace and bytes."""
    diff = _git(repo, "diff-tree", "-p", "--binary", "--no-commit-id",
                "--full-index", "--no-ext-diff", "--no-textconv",
                "--no-renames", "--root", sha, check=False)
    return diff.stdout if not diff.returncode and diff.stdout else None


def _landed_contains_history(workspace_repo, landed_repo, landed_sha):
    """Return how ``landed_sha`` contains the workspace's final committed tree."""
    workspace_head = _git(
        workspace_repo, "rev-parse", "--verify", "HEAD^{commit}", check=False,
    )
    if workspace_head.returncode:
        return None
    workspace_head = workspace_head.stdout.decode().strip()
    # Historical ancestry and identical commit diffs can both be undone by a
    # later canonical commit. Only the current live tree can authorize deletion.
    workspace_history = _git(workspace_repo, "rev-list", workspace_head, check=False)
    landed_history = _git(landed_repo, "rev-list", landed_sha, check=False)
    if workspace_history.returncode or landed_history.returncode:
        return None
    landed_commits = set(landed_history.stdout.decode().split())
    work_commits = workspace_history.stdout.decode().split()
    shared = next((commit for commit in work_commits if commit in landed_commits), None)
    # Compare net worker changes, not paths touched by inherited history.
    # A shared HEAD still needs its path guard against later live reverts.
    if shared and shared != workspace_head:
        touched = _git(workspace_repo, "diff", "--no-renames", "--name-only", "-z", shared, workspace_head, check=False)
    else:
        touched = _git(workspace_repo, "log", "--no-renames", "--name-only", "-z", "--format=", workspace_head, check=False)
    live_head = _git(landed_repo, "rev-parse", "--verify", "HEAD^{commit}", check=False)
    if touched.returncode or live_head.returncode or not touched.stdout:
        return None
    work_tree = _git(workspace_repo, "ls-tree", "-rz", "--full-tree", workspace_head, check=False)
    live_tree = _git(landed_repo, "ls-tree", "-rz", "--full-tree", live_head.stdout.decode().strip(), check=False)
    if work_tree.returncode or live_tree.returncode:
        return None
    def entries(tree):
        return dict(item.split(b"\t", 1)[::-1] for item in tree.stdout.split(b"\0") if item)
    work_entries, live_entries = entries(work_tree), entries(live_tree)
    if any(work_entries.get(path) != live_entries.get(path) for path in set(touched.stdout.split(b"\0")) - {b""}):
        return None
    if _git(
        landed_repo, "merge-base", "--is-ancestor", workspace_head, landed_sha,
        check=False,
    ).returncode == 0:
        return "ancestor"

    missing = [
        commit for commit in work_commits
        if commit not in landed_commits
    ]
    if not missing:
        return "ancestor"

    needed = set()
    for commit in missing:
        diff = _exact_commit_diff(workspace_repo, commit)
        if diff is None:
            return None
        needed.add(diff)
    for commit in landed_commits:
        diff = _exact_commit_diff(landed_repo, commit)
        if diff in needed:
            needed.remove(diff)
            if not needed:
                return "exact-diff"
    return None


def _probe_alias():
    """A fresh remote name for one probe fetch: git merges ``--config-env=remote.<alias>.url`` with any
    ``remote.<alias>.*`` in global/system config (listed first, so it wins), and a fixed name let a
    configured ``remote.candidate.url`` answer the probe instead of the computed URL (t_75080a97)."""
    return f"kanban-survivor-probe-{secrets.token_hex(8)}"


def _content_advisory(repo, head, published, *, budget=_CONTENT_SCAN_BUDGET):
    """ADVISORY ONLY: a published commit with the same normalized patch-id.

    Recorded in the sidecar as a recovery hint ("the mirror's <sha> looks like
    this work"), NEVER as authority to delete a workspace: patch-id is diff
    identity, not content identity, and the live hermes-home mirror produces
    false positives on exactly the pair this feature was designed around.

    Fetches each durable remote head shallowly into a throwaway bare repo that
    borrows ``repo``'s objects, then walks it looking for a matching patch-id.
    The deepest fetched commit is a shallow boundary — Git would diff it against
    the empty tree and invent a bogus patch-id — so it is never scanned.
    """
    target = _patch_id(repo, head)
    if target is None:
        return None
    objects = _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects").stdout.decode().strip()
    env = dict(os.environ, GIT_ALTERNATE_OBJECT_DIRECTORIES=objects)
    with tempfile.TemporaryDirectory(prefix="kanban-content-") as tmp:
        probe = Path(tmp) / "probe.git"
        _git(repo, "init", "--bare", str(probe))
        for ref in published:
            if budget <= 0:
                return None
            url = _git(repo, "remote", "get-url", ref["remote"]).stdout.decode().strip()
            fetch_env = dict(env, KANBAN_FETCH_URL=url)
            timeout = _probe_timeout(120)
            if timeout <= 0:
                return None
            alias = _probe_alias()
            try:
                fetched = _git(
                    probe, f"--config-env=remote.{alias}.url=KANBAN_FETCH_URL",
                    "fetch", "--no-tags", "--depth", str(_CONTENT_SCAN_DEPTH + 1),
                    alias, f"+refs/heads/{ref['branch']}:refs/heads/candidate",
                    env=fetch_env, check=False, timeout=timeout, network=True,
                )
            except subprocess.TimeoutExpired:
                continue
            if fetched.returncode:
                continue
            walk = _git(probe, "rev-list", "--max-count", str(_CONTENT_SCAN_DEPTH),
                        "refs/heads/candidate", env=env, check=False)
            if walk.returncode:
                continue
            for sha in walk.stdout.decode().split():
                if budget <= 0:
                    return None
                budget -= 1
                if _patch_id(probe, sha, env=env) == target:
                    return dict(ref, sha=sha, head=head, matched_by="patch-id",
                                advisory=True, patch_id=target)
            _git(probe, "update-ref", "-d", "refs/heads/candidate", env=env, check=False)
    return None


def _verify_landed(entries, workspace):
    """Verify an explicit `landed` claim against a LIVE CANONICAL repository.

    The escape hatch for work that was committed into a repo the workspace only
    mirrors. The bar (Apollo ruling, 2026-09-20): the named repository must be a
    real repository OUTSIDE every disposable root — a live tree covered by the
    fleet-backup tier — and the sha must resolve there AND be reachable from that
    tree's HEAD. Publication on a durable remote is NOT required, because the
    hermes-home mirror rewrites trees and is not a faithful copy; requiring it
    would make the claim unsatisfiable by construction.

    Every repository in the workspace must be clean and its committed history
    must be represented by a named landed commit, either by exact ancestry or
    byte-exact commit diffs. Patch-id remains advisory for remote
    mirrors; neither it nor a normalized diff can bind workspace commits.

    Every failure mode raises — an unverifiable claim must never be accepted,
    because accepting it authorises deleting the only remaining copy of the code.
    """
    verified = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise SurvivorUnavailable("survivor_unavailable: landed entry is not an object")
        repo_path, sha = entry.get("repo_path"), entry.get("sha")
        if not repo_path or not sha:
            raise SurvivorUnavailable("survivor_unavailable: landed entry needs repo_path and sha")
        repo = Path(repo_path).expanduser()
        if not repo.is_dir():
            raise SurvivorUnavailable("survivor_unavailable: landed repository missing")
        repo = repo.resolve(strict=True)
        if _git(repo, "rev-parse", "--git-dir", check=False).returncode:
            raise SurvivorUnavailable("survivor_unavailable: landed path is not a repository")
        if not _independent_storage(repo, workspace):
            # A workspace/board/temp tree is itself disposable: pointing `landed`
            # at one would let the capture authorise deleting its own only copy.
            raise SurvivorUnavailable("survivor_unavailable: landed repository is not a durable tree")
        resolved = _git(repo, "rev-parse", "--verify", f"{sha}^{{commit}}", check=False)
        if resolved.returncode:
            raise SurvivorUnavailable("survivor_unavailable: landed commit not in repository")
        sha = resolved.stdout.decode().strip()
        if _git(repo, "merge-base", "--is-ancestor", sha, "HEAD", check=False).returncode:
            raise SurvivorUnavailable("survivor_unavailable: landed commit not reachable from HEAD")
        record = {"repository": str(repo), "sha": sha, "matched_by": "canonical",
                  "branch": _git(repo, "rev-parse", "--abbrev-ref", "HEAD",
                                 check=False).stdout.decode().strip() or "HEAD"}
        published = list(_published_refs(repo, workspace))
        ref = _remote_survivor(repo, sha, published)
        if ref:
            record["published"] = {"remote": ref["remote"], "branch": ref["branch"],
                                   "sha": ref["sha"], "matched_by": "sha"}
        else:
            hint = _content_advisory(repo, sha, published)
            if hint:
                # Advisory: same diff on the mirror. Not why we accepted.
                record["published"] = {"remote": hint["remote"], "branch": hint["branch"],
                                       "sha": hint["sha"], "matched_by": "patch-id",
                                       "advisory": True}
        verified.append(record)

    workspace_repos = _repos(workspace)
    if not workspace_repos or _loose_files(workspace, workspace_repos):
        raise SurvivorUnavailable("survivor_unavailable: landed workspace has uncaptured files")
    used_entries = set()
    for repo in workspace_repos:
        status = _git(repo, "status", "--porcelain", "--untracked-files=all", check=False)
        if status.returncode or status.stdout:
            raise SurvivorUnavailable("survivor_unavailable: landed workspace is not clean")
        workspace_head = _git(repo, "rev-parse", "--verify", "HEAD^{commit}", check=False)
        if workspace_head.returncode:
            raise SurvivorUnavailable("survivor_unavailable: workspace repository has no commit")
        binding = None
        for index, record in enumerate(verified):
            matched_by = _landed_contains_history(repo, Path(record["repository"]), record["sha"])
            if matched_by:
                binding = (index, record, matched_by)
                break
        if binding is None:
            raise SurvivorUnavailable(
                "survivor_unavailable: landed commit does not contain workspace history"
            )
        index, record, matched_by = binding
        used_entries.add(index)
        record.setdefault("workspace_repositories", []).append({
            "repository": str(repo.relative_to(workspace)),
            "head": workspace_head.stdout.decode().strip(),
            "matched_by": matched_by,
        })
    if used_entries != set(range(len(verified))):
        raise SurvivorUnavailable("survivor_unavailable: landed claim is unrelated to workspace")
    return verified


def _recorded_landed_claims(previous):
    """Rebuild the `landed` claim a RECORDED receipt made, or refuse legibly.

    Reclamation re-verifies the live commits a `kind: "landed"` receipt names
    before it may delete the workspace. The row is persisted JSON -- a
    hand-edited, partially written or legacy row can carry `landed: null`, a
    non-object entry, or an entry without `repository`/`sha`. Indexing such a
    row raised `TypeError`/`KeyError`, which no `except` tuple on the reaper
    path names: the workspace survived, but with no `held_reason` and no
    `workspace_held` event, so the card's recovery state was silent.
    Every malformed shape is a refusal, raised as `SurvivorUnavailable` so it
    persists through `_hold()` like any other doubt.
    """
    entries = previous.get("landed")
    if not isinstance(entries, list) or not entries:
        raise SurvivorUnavailable(
            "survivor_unavailable: recorded landed receipt is malformed (landed is not a non-empty list)"
        )
    claims = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise SurvivorUnavailable(
                "survivor_unavailable: recorded landed receipt is malformed (entry is not an object)"
            )
        repository, sha = entry.get("repository"), entry.get("sha")
        if not isinstance(repository, str) or not repository or not isinstance(sha, str) or not sha:
            raise SurvivorUnavailable(
                "survivor_unavailable: recorded landed receipt is malformed (entry needs repository and sha)"
            )
        claims.append({"repo_path": repository, "sha": sha})
    return claims


def _recorded_refs(previous):
    """The recorded `refs` list, or empty when the row's `refs` is not a list.

    A malformed `refs` (e.g. `null`) vouches for nothing; treating it as empty
    turns it into the ordinary "recorded repository missing" refusal instead of
    a `TypeError` that escapes `_hold()`.
    """
    refs = (previous or {}).get("refs")
    return refs if isinstance(refs, list) else ()


def _base(repo, published):
    # The nearest published ancestor of HEAD is a BOUNDARY commit of
    # `rev-list HEAD ^<every ref>`: git stops there precisely because the
    # commit is contained in the excluded set. That collapses one spawn per
    # ref into one spawn total, then ranks the (handful of) boundary commits
    # by distance exactly as the per-ref loop did. Verified against the
    # per-ref result on the real workspace: same base, same distance.
    present = _present_commits(repo, sorted({ref["sha"] for ref in published}))
    if not present:
        return None
    walked = _rev_list(repo, "HEAD", present, "--boundary")
    if walked.returncode:
        return None
    candidates = []
    for line in walked.stdout.decode("utf-8", "replace").split():
        if not line.startswith("-"):
            continue
        sha = line[1:]
        distance = int(_git(repo, "rev-list", "--count", f"{sha}..HEAD").stdout)
        candidates.append((distance, sha))
    if not candidates:
        # An EMPTY walk is not "no base" -- it is the strongest possible base.
        # git printed nothing because HEAD itself is contained in the excluded
        # set, which is exactly the per-ref case `merge-base HEAD <ref>` == HEAD
        # at distance 0 (the minimum, so it always won). Returning None here
        # instead downgrades a pushed-but-dirty repo from a `patch` survivor to
        # a whole-tree `bundle`.
        head = _git(repo, "rev-parse", "--verify", "HEAD", check=False)
        if head.returncode:
            return None
        return head.stdout.decode().strip() or None
    return min(candidates)[1]


#: A full object id (SHA-1 or SHA-256); anything else in `bases` is not a
#: base and must never reach git's argv, where it could parse as an option.
_OBJECT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _recorded_base(repo, recorded, published, base):
    """``recorded`` when it is a safe, NEWER base than ``base``; else ``base``.

    ``_base`` can only rank published heads present in the local object store.
    When a remote branch has moved past what this checkout fetched, its tip
    is absent and the nearest ranked head can be far older than the fork
    point, so the patch drags in the published history between them
    (t_93fba703: 111 files, 5.2 MB for a one-file card). The recorded base
    (HEAD at dispatch) is the fork point. It is used only when it is
    ``base`` or a descendant of it, an ancestor of HEAD, and contained in the
    local remote-tracking ref of a branch the durable remote still advertises,
    AND it is reachable from that branch's LIVE tip (see
    `_reachable_from_live`). Otherwise nothing changes.
    """
    if not isinstance(recorded, str) or not _OBJECT_ID.fullmatch(recorded) or recorded == base:
        return base
    # ONE spawn answers presence and containment for every tracking ref at
    # once (a missing object exits non-zero). A per-published-head loop here
    # starves the terminal transition on a many-headed fork
    # (test_kanban_terminal_transition_ref_cost), so it is checked first.
    # Keep each ref's (remote, branch): a remote name may itself contain `/`,
    # so the pair cannot be re-parsed from the tracking ref name.
    advertised = {f"refs/remotes/{ref['remote']}/{ref['branch']}": (ref["remote"], ref["branch"])
                  for ref in published}
    listed = _git(repo, "for-each-ref", "--contains", recorded, "--format=%(refname)",
                  "refs/remotes", check=False)
    if listed.returncode:
        return base
    matched = set(advertised).intersection(listed.stdout.decode("utf-8", "replace").splitlines())
    if not matched:
        return base
    if _git(repo, "merge-base", "--is-ancestor", recorded, "HEAD", check=False).returncode:
        return base
    if base is not None and _git(repo, "merge-base", "--is-ancestor", base, recorded,
                                 check=False).returncode:
        return base
    # A tracking ref is only what this checkout LAST fetched; the live branch
    # may since have been force-pushed to unrelated history, and a server may
    # still STORE the orphaned commit until gc (FleetReview P1s on #1449), so
    # neither the tracking ref nor object presence proves a fresh clone of the
    # branch can reach it. Prove reachability from the live tip instead.
    # Network only here, after every cheap local check passed; one fetch per
    # matched branch (normally one), never per published head, and ONE
    # overall budget: a hung remote must not cost 120 s per matched branch,
    # nor starve a healthy branch behind it (`_first_live`).
    if _first_live(repo, [advertised[ref] for ref in matched], recorded):
        return recorded
    return base


def _borrow_shallow(repo, bare):
    """Give ``bare`` the shallow grafts of ``repo`` when ``repo`` is shallow.

    GIT_ALTERNATE_OBJECT_DIRECTORIES lends objects, not the `shallow` file, so a
    walk in ``bare`` from a shallow clone's HEAD goes past the boundary into
    parents that were never fetched and dies rc=128 ("Failed to traverse
    parents of commit ...", t_b15005c7).
    """
    shallow = _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "shallow",
                   check=False)
    if shallow.returncode:
        return
    source = Path(shallow.stdout.decode().strip())
    if source.is_file():
        shutil.copyfile(source, Path(bare) / "shallow")


def _explain_shallow(repo, key, reason):
    """Re-raise a failed capture in a shallow clone with the remedy named."""
    probe = _git(repo, "rev-parse", "--is-shallow-repository", check=False)
    if probe.returncode or probe.stdout.strip() != b"true":
        return
    where = "." if key == "." else f"./{key}"
    raise SurvivorUnavailable(
        f"{reason} in shallow clone {where} -- the history behind its shallow boundary was "
        f"never fetched; run `git -C {where} fetch --unshallow` (or push the work) and retry"
    )


def _live_ancestor_survivor(repo, head, published):
    """A published ref whose LIVE tip contains ``head``, or None.

    `_remote_survivor` only sees advertised tips present locally. When the
    remote has moved past this checkout (always, for a stale `--depth 1`
    clone) the new tip is absent, yet HEAD is still on the branch. A local
    tracking ref containing HEAD nominates the branch; `_reachable_from_live`
    proves it against the live tip, as `_recorded_base` does.
    """
    advertised = {f"refs/remotes/{ref['remote']}/{ref['branch']}": ref for ref in published}
    if not advertised:
        return None
    listed = _git(repo, "for-each-ref", "--contains", head, "--format=%(refname)",
                  "refs/remotes", check=False)
    if listed.returncode:
        return None
    matched = set(advertised).intersection(listed.stdout.decode("utf-8", "replace").splitlines())
    names = {(advertised[name]["remote"], advertised[name]["branch"]): name for name in matched}
    found = _first_live(repo, names, head)
    return dict(advertised[names[found]], head=head, matched_by="live-ancestor") if found else None


#: TOTAL budget for one site's live-tip probes (`_recorded_base`,
#: `_live_ancestor_survivor`, `_require_live_boundary`). A timeout just keeps
#: the older published base: a larger patch, never a lost one.
_LIVE_BASE_TIMEOUT = 120
#: Live-tip probes run concurrently, at most this many at once, so a hung
#: first candidate cannot starve a healthy one behind it (Prism dbe35c381e8f).
_LIVE_PROBE_WORKERS = 4
#: A probe's cap is never below 1/this of the site budget: past that many
#: waves a share is too short to finish a fetch, so the tail goes unprobed.
_LIVE_PROBE_MAX_WAVES = 8
#: ONE network budget per `preserve()` call, threaded through every live probe
#: (`ls-remote`, live-tip fetch, content-advisory fetch) of every repository.
#: Without it one repo could spend 3 x 120 s of probes + 30 s ls-remote per
#: remote + 300 s `_snapshot`, past the 420 s `kanban_complete` tool ceiling.
#: 90 s + `_SNAPSHOT_TIMEOUT` keeps the network share of a call under it.
#: ``HERMES_KANBAN_SURVIVOR_PROBE_BUDGET`` overrides it, capped at
#: `_PROBE_BUDGET_MAX` (420 - 300 s snapshot, minus 10 s for local git work).
_PROBE_BUDGET = 90
_PROBE_BUDGET_MAX = 110
_probe_deadline = contextvars.ContextVar("kanban_survivor_probe_deadline", default=None)
#: The one live-probe thread pool of a `preserve()` call, joined when it returns.
_probe_pool = contextvars.ContextVar("kanban_survivor_probe_pool", default=None)


def _probe_budget():
    """`_PROBE_BUDGET`, or the env override in (0, `_PROBE_BUDGET_MAX`]; invalid values are ignored."""
    raw = os.environ.get("HERMES_KANBAN_SURVIVOR_PROBE_BUDGET", "").strip()
    if raw:
        try:
            parsed = float(raw)
        except ValueError:
            parsed = 0
        if parsed > 0:
            return min(parsed, _PROBE_BUDGET_MAX)
    return _PROBE_BUDGET


def _probe_end(budget):
    """Monotonic end of a ``budget``-second probe, clamped to the `preserve()` deadline."""
    end = time.monotonic() + budget
    overall = _probe_deadline.get()
    return end if overall is None else min(end, overall)


def _probe_timeout(default):
    """``default`` seconds clamped to the `preserve()` probe deadline; <= 0 means skip."""
    return _probe_end(default) - time.monotonic()


def _first_live(repo, candidates, sha):
    """The first ``(remote, branch)`` whose LIVE tip contains ``sha``, else None.

    One wall-clock site budget (`_LIVE_BASE_TIMEOUT`, clamped to the
    `preserve()` deadline) covers every candidate, at most
    `_LIVE_PROBE_WORKERS` probes at a time. Scheduling, so no healthy
    candidate starves behind hung ones (Prism dbe35c381e8f, bf66bcf399d2):

    - a free slot goes first to a branch of a remote that already ANSWERED
      (finished before its own cap), then to an untried remote, then to a
      remote whose probe is still in flight;
    - each probe is capped at ``remaining / ceil(outstanding / workers)``
      (floored at 1/`_LIVE_PROBE_MAX_WAVES` of the site budget), so queued candidates keep a
      share of the budget even when every running probe hangs.

    The first proof wins. Probes still in flight are killed (process group)
    on return, so nothing outlives the call.
    """
    pending = sorted(set(candidates))
    if not pending:
        return None
    end = _probe_end(_LIVE_BASE_TIMEOUT)
    floor = (end - time.monotonic()) / _LIVE_PROBE_MAX_WAVES
    workers = _LIVE_PROBE_WORKERS
    shared = _probe_pool.get()
    pool = shared or concurrent.futures.ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="kanban-live-probe")
    group = _ProbeGroup()
    inflight, answered, touched = {}, set(), set()

    def run(pair, cap):
        # The deadline is read when the probe STARTS, not when it was queued.
        remaining = min(cap, end) - time.monotonic()
        if remaining <= 0:
            return False
        token = _probe_group.set(group)
        try:
            return _reachable_from_live(repo, pair[0], pair[1], sha, timeout=remaining)
        finally:
            _probe_group.reset(token)

    def pick():
        for preferred in (lambda r: r in answered, lambda r: r not in touched):
            for pair in pending:
                if preferred(pair[0]):
                    return pair
        return pending[0]

    try:
        while pending or inflight:
            while pending and len(inflight) < workers:
                left = end - time.monotonic()
                if left <= 0:
                    break
                pair = pick()
                pending.remove(pair)
                waves = -(-(len(pending) + len(inflight) + 1) // workers)
                cap = time.monotonic() + min(left, max(left / waves, floor))
                inflight[pool.submit(run, pair, cap)] = (pair, cap)
                touched.add(pair[0])
            left = end - time.monotonic()
            if not inflight or left <= 0:
                break
            done, _ = concurrent.futures.wait(
                inflight, timeout=left, return_when=concurrent.futures.FIRST_COMPLETED)
            for future in done:
                pair, cap = inflight.pop(future)
                if future.exception() is None and future.result():
                    return pair
                if future.exception() is None and time.monotonic() < cap:
                    answered.add(pair[0])
        return None
    finally:
        group.stop()
        for future in inflight:
            future.cancel()
        if shared is None:
            pool.shutdown(wait=True, cancel_futures=True)


def _reachable_from_live(repo, remote, branch, sha, *, timeout=_LIVE_BASE_TIMEOUT):
    """True only if ``sha`` is an ancestor of ``remote``'s LIVE ``branch`` tip.

    Fetches the branch into a throwaway bare repository that borrows
    ``repo``'s objects (the `_content_advisory` pattern), so the workspace's
    own refs and object store are never written. A ref at ``sha`` in the
    probe makes negotiation advertise it as a ``have``, so when ``sha`` is on
    the branch the server sends only ``sha..tip``, not the whole history.
    """
    objects = _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects",
                   check=False)
    url = _git(repo, "remote", "get-url", remote, check=False)
    # The probe must share the workspace's object format: a default (SHA-1)
    # probe rejects a 64-hex SHA-256 base at `update-ref`.
    fmt = _git(repo, "rev-parse", "--show-object-format", check=False)
    if objects.returncode or url.returncode or fmt.returncode:
        return False
    env = dict(os.environ, GIT_ALTERNATE_OBJECT_DIRECTORIES=objects.stdout.decode().strip())
    with tempfile.TemporaryDirectory(prefix="kanban-base-") as tmp:
        probe = Path(tmp) / "probe.git"
        try:
            _git(repo, "init", "-q", "--bare",
                 f"--object-format={fmt.stdout.decode().strip()}", str(probe))
            _borrow_shallow(repo, probe)
            if _git(probe, "update-ref", "refs/heads/recorded", sha, env=env,
                    check=False).returncode:
                return False
            alias = _probe_alias()
            fetched = _git(
                probe, f"--config-env=remote.{alias}.url=KANBAN_FETCH_URL",
                "fetch", "-q", "--no-tags", alias,
                f"+refs/heads/{branch}:refs/heads/candidate",
                env=dict(env, KANBAN_FETCH_URL=url.stdout.decode().strip()),
                check=False, timeout=timeout, network=True,
            )
            if fetched.returncode:
                return False
            return _git(probe, "merge-base", "--is-ancestor", sha, "refs/heads/candidate",
                        env=env, check=False).returncode == 0
        except (subprocess.TimeoutExpired, SurvivorUnavailable, OSError):
            return False


def _snapshot(repo, base, prefix, *, irreversible_delete=False):
    """A bundle when ``base`` is None, else a binary patch against ``base``.

    ``irreversible_delete`` (used by ``_capture`` only when the full binary
    patch exceeds the attachment limit) re-cuts it with
    ``--irreversible-delete``. That only
    omits the PREIMAGE of wholly deleted files, and a patch against ``base``
    only ever deletes files that exist in ``base`` -- a published commit, so
    every omitted byte is derivable from it (``--full-index`` keeps the exact
    blob ids that name them). Added and modified content is untouched, so any
    new byte is still captured in full, and an over-limit result still
    refuses in ``_store``. t_3684ae00's truncated checkout is the measured
    case: 12,318 deletions, 0 added lines, 164.8 MB full vs 2.7 MB cut
    (Argus r1 F3). The cut patch does not ``git apply`` as-is (git refuses a
    removal without contents); recovery is ``git rm`` of the listed paths,
    so the full form stays the default whenever it fits.
    """
    with tempfile.TemporaryDirectory(prefix="kanban-index-") as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / "index"))
        index = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-path", "index").stdout.decode().strip())
        if index.exists():
            # Preserve the index timestamp: Git uses it to detect racy-clean entries.
            shutil.copy2(index, env["GIT_INDEX_FILE"])
        else:
            _git(repo, "read-tree", "--empty", env=env)
        _git(repo, "add", "-A", "--", ".", env=env, lazy_fetch=True)
        if base is None:
            tree = _git(repo, "write-tree", env=env).stdout.decode().strip()
            head = _git(repo, "rev-parse", "--verify", "HEAD", check=False)
            parents = ["-p", head.stdout.decode().strip()] if head.returncode == 0 else []
            identity = dict(env, GIT_AUTHOR_NAME="Kanban recovery", GIT_COMMITTER_NAME="Kanban recovery",
                            GIT_AUTHOR_EMAIL="kanban@localhost", GIT_COMMITTER_EMAIL="kanban@localhost",
                            GIT_AUTHOR_DATE="2000-01-01T00:00:00Z", GIT_COMMITTER_DATE="2000-01-01T00:00:00Z")
            commit = _git(repo, "commit-tree", tree, *parents, "-m", "Kanban workspace recovery", env=identity).stdout.decode().strip()
            recovery = Path(tmp) / "recovery.git"
            _git(repo, "init", "--bare", str(recovery))
            _borrow_shallow(repo, recovery)
            objects = _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects").stdout.decode().strip()
            bundle_env = dict(os.environ, GIT_ALTERNATE_OBJECT_DIRECTORIES=objects)
            _git(recovery, "update-ref", "refs/heads/implementation", commit, env=bundle_env)
            _git(recovery, "symbolic-ref", "HEAD", "refs/heads/implementation", env=bundle_env)
            bundle = Path(tmp) / "implementation.bundle"
            # A shallow bundle omits everything behind the boundary. Excluding the
            # boundary commits makes the header declare them as prerequisites, so
            # an empty repo refuses it at `verify` instead of calling it complete
            # and then dying "Failed to traverse parents" on clone/fetch.
            # A stale line naming an absent object is no boundary, and as `^<sha>`
            # it would kill `bundle create` with "bad object"; drop it.
            grafts = recovery / "shallow"
            boundary = grafts.read_bytes().split() if grafts.is_file() else []
            if boundary:
                present = _git(recovery, "cat-file", "--batch-check=%(objectname)",
                               env=bundle_env, input=b"\n".join(boundary) + b"\n")
                boundary = [line for line in present.stdout.split(b"\n")
                            if line and not line.endswith(b" missing")]
            _git(recovery, "bundle", "create", str(bundle), "--all", "--stdin", env=bundle_env,
                 input=b"".join(b"^" + sha + b"\n" for sha in boundary), lazy_fetch=True)
            return bundle.read_bytes()
        return _git(
            repo, "diff", "--cached", "--relative", "--binary", "--full-index", "--no-ext-diff",
            "--no-textconv", "--no-renames", *(["--irreversible-delete"] if irreversible_delete else []),
            f"--src-prefix=a/{prefix}", f"--dst-prefix=b/{prefix}", base, "--", ".", env=env,
            lazy_fetch=True, timeout=_SNAPSHOT_TIMEOUT,
        ).stdout


#: A full binary diff of a large truncated checkout is legitimately slow (the
#: 164.8 MB t_3684ae00 case); 30 s is the probe budget, not the content one.
_SNAPSHOT_TIMEOUT = 300


def _capture(repo, key, workspace, recorded=None, *, retain_unbased_history=False):
    """One repository's survivor material: (remote ref, base, snapshot bytes).

    ``recorded`` is the dispatch-time base. With ``retain_unbased_history``,
    (None, None, None) means retain the checkout instead of bundling its history.
    """
    storage_cache = {}
    published = list(_published_refs(repo, workspace, storage_cache))
    head = _git(repo, "rev-parse", "--verify", "HEAD", check=False)
    # One status read (cached, see _status_records) serves the dirty check AND the residue proof.
    # `dirty` keeps its old meaning: tracked changes + untracked files, ignored (`!!`) entries excluded.
    dirty = any(rec[:2] != "!!" for rec in _status_records(repo))
    if (not dirty or _residue_only(repo)) and head.returncode == 0:
        sha = head.stdout.decode().strip()
        # A rewriting mirror republishes the same content under a new sha, so
        # sha equality can never hold for a home clone. The fallback is the
        # LIVE CANONICAL TREE the workspace was cloned from — never a patch-id
        # hit, which is diff identity only.
        ref = (_remote_survivor(repo, sha, published)
               or _canonical_survivor(repo, sha, workspace, storage_cache)
               or _live_ancestor_survivor(repo, sha, published))
        if ref and ref.get("matched_by") == "canonical":
            hint = _content_advisory(repo, sha, published)
            if hint:
                ref = dict(ref, mirror_hint={
                    "remote": hint["remote"], "branch": hint["branch"],
                    "sha": hint["sha"], "matched_by": "patch-id", "advisory": True,
                })
        if ref:
            return ref, None, None
    base = _recorded_base(repo, recorded, published, _base(repo, published))
    if base is None:
        if retain_unbased_history and head.returncode == 0:
            return None, None, None
        _require_live_boundary(repo, published)
    prefix = "" if key == "." else key + "/"
    return None, base, _snapshot(repo, base, prefix)


def _require_live_boundary(repo, published):
    """Refuse a shallow bundle whose boundary no durable remote still holds.

    A bundle cut in a shallow clone declares the boundary commits as
    prerequisites and omits their trees and every unchanged blob, so it
    restores only into a repository that already has them. Local presence
    proves nothing about that: if the upstream was deleted or force-pushed
    away, the bundle is unrestorable and deleting the workspace loses the
    work (Prism d722f02857e3). Each boundary commit must be an ancestor of a
    durable remote's LIVE branch tip (`_reachable_from_live`), nominated by a
    local tracking ref that contains it, as `_live_ancestor_survivor` does.
    """
    shallow = _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "shallow",
                   check=False)
    path = Path(shallow.stdout.decode().strip()) if shallow.returncode == 0 else None
    if path is None or not path.is_file():
        return
    # Same filter as `_snapshot`: a stale line naming an absent object is no boundary.
    boundary = _present_commits(repo, sorted(set(path.read_text(encoding="ascii").split())))
    advertised = {f"refs/remotes/{ref['remote']}/{ref['branch']}": (ref["remote"], ref["branch"])
                  for ref in published}
    for sha in boundary:
        listed = _git(repo, "for-each-ref", "--contains", sha, "--format=%(refname)",
                      "refs/remotes", check=False)
        matched = (set(advertised).intersection(listed.stdout.decode("utf-8", "replace").splitlines())
                   if listed.returncode == 0 else set())
        # `_first_live`: a hung first candidate must not starve a healthy one
        # into a false refusal (Prism dbe35c381e8f).
        if not _first_live(repo, [advertised[name] for name in matched], sha):
            spent = (" (the live-probe budget of this complete ran out, so a slow remote may be why)"
                     if _probe_timeout(_LIVE_BASE_TIMEOUT) <= 0 else "")
            raise _BoundaryUnproven(
                f"shallow boundary {sha} is not reachable from any durable remote{spent}, so a bundle "
                f"(which omits the boundary tree) could never restore; push the work to a "
                f"durable remote, or add a remote whose live branch still contains {sha}, and retry"
            )


class _BoundaryUnproven(SurvivorUnavailable):
    """`_require_live_boundary` refused; its message already names the remedy."""


_QUALIFIER = re.compile(r"[^:?#=]+=")


def _split_qualifier(claim):
    """Split an optional ``<workspace-relative-repo>=`` prefix off a claim.

    One `--survivor-pr` names ONE remote, so a multi-repository loss needs a
    way to say WHICH repository each claim covers. A bare claim keeps its
    historical meaning (the single lost repository).

    The grammar is defined by EXCLUSION, not by a whitelist of tidy directory
    names: every verifiable claim shape carries a `#` (`verify_ref` requires
    `<url>#<sha>`, `verify_pr` requires `owner/repo#N` or a `/pull/N` URL), and
    every URL shape additionally carries a `:` before any `=` it may hold in a
    query string. Excluding `:`, `?` and `#` from the prefix therefore cannot
    swallow a bare claim -- while admitting any real directory name, including
    one with a space, `@`, `+`, `~` or non-ASCII characters. A whitelist could
    not: it made the remedy the refusals PRINT (`--survivor-pr <key>=...`)
    unparseable for exactly those names, leaving that state HELD with no
    accepted input -- the unreachable-remedy bug this module exists to close.
    """
    match = _QUALIFIER.match(claim)
    if not match:
        return None, claim
    return claim[:match.end() - 1], claim[match.end():]


def _qualified_hint(keys):
    """The qualified remedy for `keys`, or an honest admission one has none.

    The refusals interpolate a real repository key into the form the operator
    is told to type. A key the qualifier grammar cannot express would print a
    remedy that does not parse -- `_split_qualifier` would hand the whole
    string to `verify_*`, the match would fail, and the state would be HELD
    with no accepted input at all. Take the WHOLE set the operator must cover,
    not just its first element: every one of them needs its own claim, so a
    single unrepresentable key elsewhere in the set makes the state
    unsatisfiable no matter how tidy the example is.
    """
    unrepresentable = sorted(k for k in keys if _split_qualifier(f"{k}=x") != (k, "x"))
    if unrepresentable:
        return (f"no qualified form exists for repository {unrepresentable[0]!r} (its name "
                "contains ':', '?', '#' or '='); rename or re-clone it under a plain path "
                "to recover")
    # Expressible by the grammar is necessary but NOT sufficient: the remedy is
    # consumed by a shell and then by argparse before `_split_qualifier` ever
    # sees it. A key starting with `-` reads as an option (`expected one
    # argument`) and a key holding a space splits into two words, so the bare
    # `--flag value` form printed an unreachable remedy for exactly those names
    # -- the same unreachable-remedy bug one layer out. `hint_arg` owns the
    # spelling that survives both.
    return hint_arg("--survivor-pr", f"{sorted(keys)[0]}=owner/repo#N")


def _unbound_keys(survivor_unbound):
    """Normalise the override into ``(bare, keys)`` -- the claims it covers.

    ``--survivor-unbound`` used to be a single invocation-wide boolean threaded
    straight into :func:`_verified_explicit`, where it stripped the task-id
    binding from EVERY claim. The multi-repository remedy this module works
    hard to keep reachable is several claims in one invocation
    (``--survivor-pr kept=owner/repo#1 --survivor-pr gone=owner/repo#2``), so
    an operator overriding the ONE claim that landed on an unrelated-looking
    branch silently accepted the others with no check that they name the card
    -- a typo, a stale number or a pasted unrelated PR recorded as that
    repository's provenance. That is the same recovery-index corruption this
    file refuses elsewhere (one claim may not vouch for several missing
    repositories; a qualifier may not name a repository still on disk).

    ``bare`` is a BARE ``--survivor-unbound`` (the historical ``store_true``
    spelling), which keeps its meaning for the single-claim shape it was
    designed for and is refused by the caller on a multi-claim invocation.
    ``keys`` are qualifier keys, where ``None`` is the key of the historical
    unqualified claim.
    """
    if survivor_unbound is True:
        return True, frozenset()
    if not survivor_unbound:
        return False, frozenset()
    if isinstance(survivor_unbound, str):
        survivor_unbound = [survivor_unbound]
    entries = list(survivor_unbound)
    if entries == [True]:
        return True, frozenset()
    return False, frozenset(
        None if entry in (None, True, "") else str(entry) for entry in entries
    )


def _live(verify, value, extra):
    """Is this claim real at all, with the binding set aside?

    Only ever asked to DISCRIMINATE a refusal that has already happened: a
    claim the remote does not know at all and a claim it knows but that does
    not name the card are different facts and deserve different diagnostics,
    and only the second has the override as a remedy.

    Asked without ``mined_for``, so :class:`_ext.AmbiguousRef` cannot arise
    (the unbound path resolves a multi-tip SHA rather than refusing it). It is
    caught anyway and read as live, because that is what it means -- the remote
    answered and the refs exist -- and because a future narrowing of the
    unbound path must not silently turn this discrimination into a crash.
    :class:`_ext.RemoteUnavailable` is deliberately NOT caught: it propagates to
    the caller's handler, which reports "could not verify", rather than being
    flattened into "not live" -- a blip must never be published as a verdict.
    """
    try:
        return verify(value, **extra) is not None
    except _ext.AmbiguousRef:
        return True


def _verified_explicit(task_id, survivor_ref, survivor_pr, *, unbound=False):
    """An operator-named survivor is a claim: verify it is real AND is THIS card's work.

    Returns ``{repository-key-or-None: ref}``. Both flags are repeatable and
    each value may be qualified as ``<repo>=<claim>`` so a multi-repository
    loss has a reachable remedy that records TRUE provenance per repository.
    An unqualified claim maps to ``None`` -- "the one lost repository" -- and
    is resolved by the caller, which is the only place that knows which one.

    "Live on GitHub" is not evidence about this card. Any unrelated OPEN or
    MERGED PR satisfies existence, and ``preserve`` treats a verified explicit
    survivor as authority for the branch that protects UNPUSHED implementation
    work -- so an unbound claim authorises deleting a workspace whose bytes may
    exist nowhere else. The claim therefore carries the same task-id binding
    the text-mined path carries: the PR branch (or the remote ref) must name
    the task.

    The legitimate operator case -- a human who knows the work landed on a
    differently-named branch -- keeps a path: ``--survivor-unbound`` accepts
    the claim without the binding and records the override on the survivor, so
    the authorisation is auditable rather than invisible.

    The override is NOT an identity gate, and must not be mistaken for one.
    Argus's round-1 review asked for one: refuse the flag unless the caller is
    not a dispatched worker, plus an interactive tty. Measured on this host
    (kanban card t_de2e348e, probe_r2_signals.py) that is not implementable -- a worker
    runs as the SAME uid as the operator (502) and can forge every
    process-local signal available:

      * ``is_dispatcher_owned_worker_context()`` fails OPEN with no
        ``HERMES_KANBAN_OWNER_PID``, so dropping the grant (``env -u``) reads
        as an operator: predicate False inherited, True stripped;
      * process ancestry survives one double-fork: the daemonized grandchild
        reports ``ppid = 1``, so nothing above it looks like a worker;
      * ``sys.stdin.isatty()`` is False in this worker and True in a
        ``pty.fork`` child it spawns itself.

    So the flag cannot be bounded by WHO calls it, and pretending otherwise
    would ship a gate that reads as security and is not. It is bounded by
    CAPABILITY instead -- see :func:`_reusable`: an unbound claim authorises
    THIS completion and never becomes standing authority that a later
    reclamation reuses without re-testing.

    NOT every corroboration is the same strength, and a weak one is NOT a
    binding. ``verify_pr`` reports WHICH field answered: a head branch or a
    claimed SHA ties the PR's *content* to the card, but a substring in the PR
    title or body is only a MENTION -- an umbrella changelog, a dependency
    note, even "does not address t_..." satisfies it.

    A mention therefore takes the SAME refusal an unrelated live claim takes,
    and needs the SAME explicit override to proceed. Marking it `unbound` and
    letting it complete anyway (the shape this function shipped with) closed
    only half the hole: :func:`_reusable` guards the RECORDED row on the
    `cleanup=True` pass, so it never sees a claim that reaches the completion
    path through :func:`_external`'s ``explicit`` arm. ``preserve`` treats
    that verified explicit survivor as authority on the workspace-missing exit
    -- so "follow-up to t_...; does not address it" could delete unpushed work
    in that moment, without any operator ever authorising it. The two paths
    now answer "is this a tie to the card's work?" identically, and the
    operator case keeps the one documented door.

    The override is PER-CLAIM. It used to be a single invocation-wide boolean
    applied to every claim, so an operator overriding the one repository whose
    work landed on an odd branch silently accepted the others with no check
    that they name the card -- and cost the correctly-bound ones their
    reclamation authority, since all of them were stamped ``unbound``. See
    :func:`_unbound_keys`.
    """
    bare_override, override = _unbound_keys(unbound)
    pending = [
        (flag, verify, extra, claim)
        for claims, flag, verify, extra in (
            (survivor_ref, "--survivor-ref", _ext.verify_ref, {"ancestry": True}),
            (survivor_pr, "--survivor-pr", _ext.verify_pr,
             {"corroborate": ("headRefName", "title", "body")}),
        )
        for claim in (claims if isinstance(claims, (list, tuple)) else [claims] if claims else [])
        if claim
    ]
    if bare_override and len(pending) > 1:
        # A bare flag cannot say WHICH claim is being vouched for, and guessing
        # would reinstate exactly the invocation-wide behaviour this replaced.
        raise SurvivorUnavailable(
            "survivor_unavailable: --survivor-unbound is per-claim; with more than one "
            "claim, name the repository it applies to (--survivor-unbound <repository>)"
        )
    unclaimed = override - {_split_qualifier(claim)[0] for _, _, _, claim in pending}
    if unclaimed:
        # A no-op override is an operator typo, and a silent one would leave
        # the claim they meant to vouch for still refused -- or, worse, read
        # as though the binding had been relaxed when it was not.
        raise SurvivorUnavailable(
            "survivor_unavailable: --survivor-unbound names no claim in this invocation "
            f"({', '.join(sorted(str(k) for k in unclaimed))})"
        )
    resolved, unqualified = {}, None
    for flag, verify, extra, claim in pending:
        key, value = _split_qualifier(claim)
        claim_unbound = bare_override or key in override
        # A remote that did not ANSWER is not evidence about the claim. Keep
        # the two outcomes apart at the seam: ``None`` is a verdict from the
        # remote, ``RemoteUnavailable`` is the absence of one. Collapsing them
        # let a rate limit or network blip be reported -- and persisted to
        # ``held_reason`` and the ``workspace_held`` event that ``kanban_show``
        # replays -- as the false statement "is live but does not name <card>",
        # whose offered remedy is to drop the very binding this path adds
        # (kanban card t_de2e348e, Argus round 3).
        if flag == "--survivor-ref" and "#" not in value:
            # A bare SHA names no remote to verify against. Say what shape is
            # accepted instead of "could not verify against the remote", which
            # read as a network fault (t_a887cce3, 2026-09-24).
            raise SurvivorUnavailable(
                f"survivor_unavailable: {flag} {_ext.redact(claim)} names no remote; {_ext.HINT}"
            )
        try:
            ref = verify(value, mined_for=None if claim_unbound else task_id, **extra)
            if ref is None:
                # The claim is unverified and may carry a token: echo it redacted only.
                if not claim_unbound and _live(verify, value, extra):
                    accepted = (
                        "; a --survivor-ref must be a branch/tag tip naming it, or a commit "
                        "reachable from the default branch whose subject names it"
                        if flag == "--survivor-ref" else ""
                    )
                    raise _refusal(
                        f"survivor_unavailable: {flag} {_ext.redact(claim)} is live but does not "
                        f"name {task_id}, so it is not evidence of THIS card's work{accepted}",
                        hint=True,
                    )
                raise SurvivorUnavailable(
                    f"survivor_unavailable: could not verify {flag} {_ext.redact(claim)} "
                    f"against the remote; {_ext.HINT}"
                )
        except _ext.Unverified as exc:
            # The remote answered and said why the claim fails (e.g. the SHA
            # is not reachable from the default branch). Say it.
            raise SurvivorUnavailable(
                f"survivor_unavailable: could not verify {flag} {_ext.redact(claim)}: {exc}"
            ) from exc
        except _ext.AmbiguousRef as exc:
            # A THIRD outcome, and reporting it as either of the other two lies.
            # The remote answered, and it answered with several refs that all
            # name the card -- so "could not verify against the remote" is
            # false, and "does not name <card>" is its opposite. Name the tips
            # and keep the hint: the override is a real remedy here, because it
            # drops the binding that is doing the narrowing.
            raise _refusal(
                f"survivor_unavailable: {flag} {_ext.redact(claim)} is the tip of "
                f"{len(exc.tips)} refs that all name {task_id} "
                f"({', '.join(_ext.redact(tip) for tip in exc.tips)}), so which one carries "
                f"THIS card's work cannot be established; name it with --survivor-pr",
                hint=True,
            ) from exc
        except _ext.RemoteUnavailable as exc:
            raise SurvivorUnavailable(
                f"survivor_unavailable: could not verify {flag} {_ext.redact(claim)} "
                f"against the remote ({_ext.redact(str(exc))}); {_ext.HINT}"
            ) from exc
        if not claim_unbound and ref.get("corroborated_by") in _WEAK_CORROBORATION:
            # Same refusal as an unrelated live claim, because it is the same
            # fact: the remote answered, and what it said is not a tie to this
            # card's work. Naming the field keeps the diagnostic honest -- the
            # operator can read the PR's own prose and decide.
            raise _refusal(
                f"survivor_unavailable: {flag} {_ext.redact(claim)} names {task_id} only in "
                f"its {ref['corroborated_by']}, which is a mention, not a tie to THIS "
                f"card's work",
                hint=True,
            )
        if claim_unbound:
            # Record WHO authorised an unbound claim and WHY it is unbound:
            # _record replays the survivor into the task's event log, so the
            # authorisation is auditable.
            ref = dict(ref, unbound=True, claimed_by=_claimant())
            _log.warning("Unbound survivor accepted for task %s by %s (%s): %s",
                         task_id, ref["claimed_by"],
                         ref.get("corroborated_by") or "operator override",
                         _ext.redact(claim))
        if key is None:
            # An unqualified claim means "the one lost repository", so two
            # of them are ambiguous in exactly the way the qualified/
            # unqualified mix below is. Before the flags became repeatable
            # this was unreachable (one value each), and keeping the first
            # silently recorded A as the provenance for a repository whose
            # survivor may have been B -- a false entry in the recovery
            # index, with no diagnostic, after a remote verification had
            # already been spent on both.
            if unqualified is not None:
                raise SurvivorUnavailable(
                    "survivor_unavailable: two unqualified operator survivors are ambiguous; "
                    "qualify each claim as <repository>=<claim>"
                )
            unqualified = ref
            continue
        if key in resolved:
            raise SurvivorUnavailable(
                f"survivor_unavailable: two operator survivors name the same repository ({key})"
            )
        resolved[key] = ref
    if unqualified is not None:
        if resolved:
            raise SurvivorUnavailable(
                "survivor_unavailable: mixing qualified and unqualified operator survivors is "
                "ambiguous; qualify every claim as <repository>=<claim>"
            )
        return {None: unqualified}
    return resolved


#: Corroboration that is only a MENTION of the card, never a tie to its work.
_WEAK_CORROBORATION = frozenset({"title", "body"})


def _refusal(message, *, hint=False):
    """Build the refusal, keeping the override out of the PERSISTED text.

    ``preserve`` writes the refusal to ``held_reason`` and to a
    ``workspace_held`` event, and ``kanban_show`` replays events to a worker's
    model. A hint baked into the message therefore reaches readers that the
    raising process never inspected -- including a worker redispatched onto a
    card an OPERATOR refused earlier. So the flag name is not in the string at
    all; it rides on the exception and is rendered at the CLI boundary, where
    the environment being tested belongs to the caller actually reading it.
    """
    exc = SurvivorUnavailable(message)
    if hint:
        exc.override_hint = (
            "re-run with --survivor-unbound if the work really did land on an "
            "unrelated-looking branch"
        )
    return exc


def render_override_hint(exc):
    """Append an exception's override hint for a caller entitled to read it.

    A worker's environment carries the dispatcher's grant, so treat the mere
    PRESENCE of that grant as "someone other than an operator is reading",
    without asking whether the grant belongs to this process: for a hint,
    unlike for an authority check, over-suppressing costs only an operator one
    ``--help``.
    """
    hint = getattr(exc, "override_hint", "")
    if not hint or any(
        os.environ.get(key) for key in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID")
    ):
        return str(exc)
    return f"{exc}; {hint}"


def _claimant():
    """Attribute an unbound claim to the OS user, not to a chosen string.

    ``getpass.getuser()`` consults ``LOGNAME``/``USER``/``LNAME``/``USERNAME``
    before the passwd database, so anything that can invoke the CLI can also
    choose the name recorded against a workspace delete -- including a worker
    writing ``claimed_by="operator"``. That is not attribution; the whole
    safety argument for the override is that the authorisation is auditable.
    Resolve the real uid instead, and record the number alongside the name so
    the audit trail survives a host with no passwd entry at all.
    """
    uid = os.getuid() if hasattr(os, "getuid") else None
    if uid is None:
        return "unknown"
    try:
        import pwd

        return f"{pwd.getpwuid(uid).pw_name} (uid {uid})"
    except (KeyError, OSError, ImportError):  # containers, CI, Windows
        return f"uid {uid}"


def _bound(survivor):
    """True when EVERY ref in ``survivor`` is bound to the card.

    The single place "is this survivor standing delete authority?" is decided,
    so the completion path and the reclamation path cannot answer it
    differently -- which is exactly what happened: :func:`_reusable` guarded
    `cleanup=True` against a RECORDED row, and an unbound-by-MENTION claim
    reached the completion path through :func:`_external`'s ``explicit`` arm,
    which `_reusable` never sees.

    The ``isinstance`` guard is not defensive decoration. Every other reader of
    ``previous["refs"]`` in this module applies it (``_unshrunk``, the cleanup
    carry-forward, ``_merge_refs``, ``_vouched_repositories``) because a
    recorded row can hold a non-dict entry -- a hand-edited board, a partially
    written or legacy row, a future writer. ``ref.get(...)`` on one raises
    ``AttributeError``, which is NOT in ``preserve()``'s ``except`` tuple nor
    in ``remove_workspace_dir``'s, so it escapes past ``_hold()`` and skips the
    fail-closed contract entirely -- the same class of outage as the ``_repos``
    PermissionError incident. A malformed entry vouches for nothing, so it is
    treated as UNBOUND rather than skipped: fail closed on junk.
    """
    refs = (survivor or {}).get("refs") or ()
    return not any(not isinstance(ref, dict) or ref.get("unbound") for ref in refs)


def _reusable(previous):
    """Reclamation may reuse a RECORDED survivor only if it was bound to the card.

    This is the bound on the override, and the reason it needs no identity
    check. An unbound claim is a human assertion that work landed somewhere the
    kernel cannot corroborate; ``preserve(cleanup=True)`` does not re-verify,
    it reuses whatever completion recorded. So an unbound claim recorded once
    would otherwise become STANDING authority to discard this workspace on
    every later reclamation, without the claim ever being re-tested.

    Measured on the workspace-missing reclamation branch, where ``previous`` is
    the SOLE authority (kanban card t_de2e348e, probe_r2_branches.py, P1): an unbound
    recorded claim HELDs, a bound one is REUSED, and no claim HELDs -- so the
    gate discriminates on exactly the field it names and can still say yes.

    Refusing the reuse cuts the override down to what the legitimate operator
    case needs -- closing a card whose workspace is already gone -- and keeps
    the fail-closed HOLD otherwise. A caller who wants a workspace discarded
    must re-assert against the tree in front of them rather than inherit a
    stale authorisation.
    """
    return previous if _bound(previous) else None


def _loose_files(workspace, repos, prune=None):
    """True when the workspace holds entries outside every repository.

    A remote ref vouches only for the repositories it was resolved from; files
    beside them (notes, scripts, a tarball) are captured by nothing, so an
    inferred survivor must never trade them for a delete.

    Bounded by the same budget as `_repos` for the same reason, and pruned by
    the same derived-directory set -- a `node_modules` tree is not evidence a
    survivor has to vouch for, and descending into one is what made this walk
    unbounded.
    """
    budget = _walk_budget()
    visited = 0
    stack = [Path(workspace)]
    while stack:
        here = stack.pop()
        visited += 1
        if visited > budget:
            raise _over_budget("loose-file scan", workspace, visited, budget)
        if here in repos:
            continue
        try:
            with os.scandir(here) as it:
                entries = list(it)
        except PermissionError as exc:
            log.warning("kanban survivor: skipping unreadable dir %s (%s)", here, exc.strerror)
            continue
        children = []
        for entry in entries:
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                # Unreadable metadata cannot be classified as "no evidence".
                return True
            if entry.is_symlink():
                # A symlink is an entry no repository's ref vouches for. The
                # previous form reported it via `is_symlink` on the child; the
                # scandir form has to test it before the directory branch, or a
                # symlink to a directory would be silently skipped.
                return True
            if is_dir:
                if entry.name not in _DERIVED_DIRS:
                    children.append(Path(entry.path))
                continue
            return True
        stack.extend(c for c in children if not (prune and prune(c)))
    return False


def _remote_urls(repos):
    urls = []
    for repo in repos:
        for remote in _git(repo, "remote", check=False).stdout.decode().splitlines():
            url = _git(repo, "remote", "get-url", remote, check=False)
            if url.returncode == 0:
                urls.append(url.stdout.decode().strip())
    return urls


def _external(conn, task_id, metadata, evidence, urls, explicit, *, discover, cleanup, previous):
    """Infer a survivor only for work that claims one.

    An operator-named flag is authority and always applies. Text mining is a
    guess: it stays behind the claim test that decides whether the absence of
    a survivor is an error, and it never runs during reclamation -- cleanup
    reuses the survivor recorded at completion or holds. Re-mining a hint
    there would turn a fail-closed HOLD into a delete.

    The recorded survivor is filtered through :func:`_reusable`: an UNBOUND
    claim authorised one completion and is not standing authority to delete a
    workspace a later reclamation can still see. This is the single place
    ``previous`` becomes a delete authorisation, so the bound lives here rather
    than at the two ``preserve`` call sites that pass it.
    """
    if explicit:
        return {"kind": "ref", "refs": [dict(ref, repository=key or ".")
                                        for key, ref in sorted(explicit.items(), key=lambda i: i[0] or "")]}
    if cleanup:
        return _reusable(previous)
    ref = _ext.discover(conn, task_id, metadata, evidence, urls) if discover else None
    return {"kind": "ref", "refs": [dict(ref, repository=".")]} if ref else None


_PATCH_KEYS = ("path", "sha256", "bytes", "sidecar")

def _carries_recovery_artifact(survivor):
    """Does this row's OWN sidecar stand beside recoverable bytes?

    `sidecar` alone does not make a row a recovery pointer. Two kinds write an
    `implementation.json` that is pure METADATA -- `landed` (which repo/sha a
    live canonical tree holds the work at) and the canonical `ref` arm (which
    LIVE tree holds a sha the published remote does not carry). Neither stores
    a byte of the implementation: the durable copy is the named repository.

    A genuine recovery row does store bytes, and always alongside a pointer to
    them -- `path` for a concatenated `implementation.patch`, `bundles` for
    git bundles. Discriminating on the ARTIFACT rather than on the `kind`
    label covers both new metadata-only kinds at once and keeps covering any
    later one, and it cannot be fooled by a row `_unshrunk` has already
    relabelled.

    Getting this wrong corrupts the durable recovery index rather than merely
    mislabelling it: a metadata sidecar treated as a patch makes `_unshrunk`
    relabel the row `kind: "patch"` with `notice: "NOT PUSHED"` and a
    `patches` list of JSON manifests holding no patch bytes, after the
    workspace has already been deleted (2026-09-23 review of #796).
    """
    entry = survivor or {}
    return bool(entry.get("path") or entry.get("bundles"))


def _patch_pointers(survivor):
    """Every stored patch a survivor row points at, top-level slot first.

    A row carries ONE patch in its top-level `path`/`sha256`/`bytes`/`sidecar`
    slot, because a capture concatenates every repository's diff into a single
    `implementation.patch`. Two captures cannot share that slot, so a row that
    must retain a patch from an earlier capture as well keeps the extras in
    `patches`. Reading through one accessor keeps every consumer -- the
    non-shrink guard and the sidecar manifest scan -- seeing all of them.

    The top-level slot is gated by :func:`_carries_recovery_artifact` so a
    metadata-only `landed`/canonical-`ref` sidecar is not mistaken for stored
    patch bytes. Entries already displaced into `patches` are NOT re-gated:
    they were vetted when they were displaced, and a bundle row's pointer
    legitimately carries only a `sidecar` once its `bundles` have been merged
    into the fresh row.
    """
    pointers = []
    row = survivor if isinstance(survivor, dict) else {}
    for index, entry in enumerate((row, *(row.get("patches") or ()))):
        if not isinstance(entry, dict):
            continue
        pointer = {key: entry.get(key) for key in _PATCH_KEYS}
        if index == 0 and not _carries_recovery_artifact(entry):
            continue
        if pointer["path"] or pointer["sidecar"]:
            pointers.append(pointer)
    return pointers


def _sidecar_repositories(survivor):
    """Repository keys a stored PATCH accounts for, read from its own manifest.

    A patch keys no repository in the recorded row -- only the
    `implementation.json` sidecar this module writes beside it carries the
    `repositories` list. Excluding patches entirely made an already-completed
    card re-HOLD forever at reclamation: `absent` stayed empty, the relaxation
    never ran, `missing` survived and the `if not explicit` raise fired on a
    claim that a patch had already honoured -- and it is precisely the
    uncommitted-work case where the patch is the ONLY copy.

    Read the manifest rather than letting a patch vouch for anything: an
    unreadable or malformed sidecar vouches for NOTHING, so the guard that
    gates the relaxation stays keyed and fails closed.
    """
    path = (survivor or {}).get("sidecar")
    if not path:
        return set()
    try:
        manifest = json.loads(Path(path).read_bytes())
    except (OSError, ValueError):
        return set()
    return {entry["repository"] for entry in (manifest.get("repositories") or ())
            if isinstance(entry, dict) and isinstance(entry.get("repository"), str)}


def _all_sidecar_repositories(survivor):
    """`_sidecar_repositories` over EVERY patch pointer the row carries.

    A patch displaced into `patches` still vouches for the repositories its
    own manifest names -- that is the whole reason it was kept -- so the
    non-shrink comparison and the `missing <= absent` coverage test must read
    it too, or retaining the pointer would buy nothing.
    """
    keys = set()
    for pointer in _patch_pointers(survivor):
        keys |= _sidecar_repositories(pointer)
    return keys


def _vouched_repositories(survivor):
    """Repository keys a RECORDED survivor actually accounts for.

    A survivor vouches for a repository through a ref (remote-verified, or an
    operator flag), through a stored bundle, or through a stored patch whose
    sidecar manifest names it.
    """
    keys = set()
    for shape in ("refs", "bundles"):
        for entry in ((survivor or {}).get(shape) or ()):
            if isinstance(entry, dict) and isinstance(entry.get("repository"), str):
                keys.add(entry["repository"])
    return keys | _all_sidecar_repositories(survivor)


def _authoritative_repositories(survivor):
    """Repository keys a RECORDED survivor may authorise RECLAMATION for.

    :func:`_vouched_repositories` answers "does the recovery index account for
    this repository?" and must keep counting unbound refs, or the non-shrink
    guard would drop them from the index. Deletion authority is a narrower
    question with a different answer for exactly one shape: an UNBOUND operator
    ref is a human assertion the kernel could not corroborate, and
    :func:`_reusable` limits it to the one completion that asserted it.

    The `missing <= absent` relaxation in :func:`preserve` consulted the wide
    set, so an unbound `--survivor-pr` for a vanished repository recorded at
    completion became standing authority in the SAME call's cleanup: the root
    repository ignored the vanished one's directory, nothing captured it, and
    reclamation `rmtree`d committed-but-unpublished bytes (Argus P9, t_60592755,
    on both #924's base and head). Stored bundles and patches still vouch --
    they hold the bytes themselves.
    """
    keys = set()
    for entry in ((survivor or {}).get("refs") or ()):
        if isinstance(entry, dict) and isinstance(entry.get("repository"), str) \
                and not entry.get("unbound"):
            keys.add(entry["repository"])
    for entry in ((survivor or {}).get("bundles") or ()):
        if isinstance(entry, dict) and isinstance(entry.get("repository"), str):
            keys.add(entry["repository"])
    return keys | _all_sidecar_repositories(survivor)


_SHA1 = re.compile(r"[0-9a-f]{40}")


def _holds_commit_by_stat(path, sha):
    """Stat-only proof that the repository at `path` still holds `sha`.

    `_replaced_orphans` runs on every completion AND reclamation pass, and the
    terminal transition is gated on a fixed git-spawn budget
    (test_kanban_terminal_transition_ref_cost). The common case -- the same
    repository, dispatch commit still a loose object or still HEAD's ref --
    is answerable from the object/ref files without a process.

    Only POSITIVE answers are trusted: a loose object file named `sha` in THIS
    repository's own `.git` directory, or `HEAD`'s ref file naming it, cannot
    exist in a re-initialised repository. Anything else (a gitfile worktree,
    packed objects or refs, an unreadable file) returns False and the caller
    falls back to `git cat-file -e`, so this never decides "replaced".
    """
    if not isinstance(sha, str) or not _SHA1.fullmatch(sha):
        return False
    gitdir = path / ".git"
    try:
        if not gitdir.is_dir():
            return False
        if (gitdir / "objects" / sha[:2] / sha[2:]).is_file():
            return True
        head = (gitdir / "HEAD").read_text(encoding="ascii").strip()
        if head.startswith("ref: "):
            name = head[5:].strip()
            if ".." in name.split("/"):
                return False
            head = (gitdir / name).read_text(encoding="ascii").strip()
        return head == sha
    except (OSError, ValueError):
        return False


def _replaced_orphans(workspace, bases):
    """Recorded repositories re-initialised in place over ignored bytes.

    `bases` binds a repository KEY to the commit it held at dispatch; the key
    alone is not identity. Remove `a/.git`, `git init a` again and ignore the
    old files, and every existing check is satisfied: `_repos` still returns
    `a`, `bases - keys` is empty, `status --untracked-files=all` is clean -- yet
    the new HEAD cannot reach the recorded commit, whose objects went with the
    old `.git`, and the ignored files on disk are the only copy of that work.
    Neither a landed claim nor a capture of the NEW repository covers them
    (Argus P8, t_60592755: completion landed, workspace deleted, live and
    bundle both lacked the bytes).

    The discriminator is both conditions at once, which is what keeps the
    positive control completing: the recorded commit is not an object in the
    repository now at that path (identity replaced), AND that repository
    ignores non-derived files (bytes no survivor can carry). A replacement
    that commits the old files instead is captured normally.

    Returns ``{key: [ignored entries...]}``; empty when nothing is orphaned.
    """
    orphans = {}
    for key, sha in sorted((bases or {}).items()):
        if not sha:
            continue
        path = workspace if key == "." else workspace / key
        if not _is_repo_on_disk(path):
            # Vanished outright (the `missing` arms own that shape), or a `.`
            # base recorded from an ENCLOSING repository -- re-initialising in
            # place would put a `.git` here. A stat, not a spawn: this runs on
            # every completion and reclamation pass (ref-cost gate).
            continue
        # A dead linked-worktree stub fails every probe below and would be
        # reported as "replaced in place ... <unreadable>", which it is not:
        # nothing was re-initialised, the admin dir is gone. A stub whose files
        # are a published tree holds no unique bytes; otherwise name it.
        if _dead_stub_survivor(path, workspace, sha):
            continue
        _explain_dead_worktree_stub(path, key, bases)
        if _holds_commit_by_stat(path, sha) or \
                _git(path, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0:
            continue  # same identity (or history still holds the dispatch commit)
        listed = _git(path, "ls-files", "-z", "--others", "--ignored", "--exclude-standard",
                      "--directory", "--", ".", check=False)
        if listed.returncode:
            # Cannot enumerate what is ignored: that is doubt, not "nothing".
            orphans[key] = ["<unreadable>"]
            continue
        entries = []
        for raw in listed.stdout.split(b"\0"):
            name = raw.decode(errors="replace").rstrip("/")
            if not name or any(part in _DERIVED_DIRS for part in Path(name).parts):
                continue
            if _is_repo_on_disk(path / name):
                continue  # a nested repository is enumerated in its own right
            entries.append(name)
        if entries:
            orphans[key] = entries
    return orphans


def _patch_carry(previous, survivor):
    """Recorded patch pointers the fresh row does not already hold.

    Identity is the stored path (or the sidecar's, for a bundle row that has
    only that), so re-recording an unchanged row carries nothing and a row
    cannot accumulate duplicate pointers to one artifact across repeated
    reclamation passes.
    """
    held = {p[key] for p in _patch_pointers(survivor) for key in ("path", "sidecar") if p[key]}
    return [p for p in _patch_pointers(previous)
            if not any(p[key] in held for key in ("path", "sidecar") if p[key])]


def _unshrunk(previous, survivor):
    """No write of the survivor row may shrink the recovery index.

    `_record()` does `SET survivor = excluded.survivor`, so every write stores
    exactly what its caller captured. The repository-keyed carry-forward in
    `preserve()` only fires for repositories ABSENT from disk, so it cannot
    save either of the two shapes a re-capture can silently drop for a repo
    that is STILL there:

    - a PATCH keys no repository in the recorded row at all (only the
      `implementation.json` sidecar's `repositories` list does), and
    - a recorded BUNDLE for a repository whose re-capture now finds a
      published base, so it emits a ref/patch and `bundles` comes back empty.

    Either way the row would be relabelled `kind: "ref"` -- "everything is
    pushed" -- while the only copy of that unpushed work is an orphaned
    attachment. Carry both across instead.

    A fresh capture that produced its OWN patch occupies the single top-level
    `path`/`sha256`/`bytes`/`sidecar` slot -- any surviving repository being
    dirty is enough -- so a recorded pointer cannot simply be merged into it:
    testing `not survivor.get(key)` dropped exactly the case where the recorded
    patch is the only copy of a VANISHED repository's work. Keep BOTH, with
    the already-recorded pointer holding the slot: its path and sha256 were
    published in the completion's own `result` line and are what `kanban_db`
    reports, so relocating it would break a pointer already handed out, while
    the fresh one has not been published yet. The displaced pointers live in
    `patches`, which `_patch_pointers()` reads back, so a colliding slot costs
    an entry in a list rather than the artifact.
    """
    if not survivor or not previous:
        return survivor
    carry = _patch_carry(previous, survivor)
    # The recorded pointers keep the slot in recorded order, then the fresh
    # ones; `carry` is empty whenever the fresh row already holds everything
    # the previous row did, and this is then a no-op.
    union = carry + _patch_pointers(survivor) if carry else []
    carried = {k: v for k, v in union[0].items() if v} if union else {}
    displaced = union[1:]
    kept = {b.get("repository") for b in (survivor.get("bundles") or ())
            if isinstance(b, dict)}
    bundles = [b for b in (previous.get("bundles") or ())
               if isinstance(b, dict) and b.get("repository") not in kept]
    # A repository the fresh row does not name at all is one this write would
    # drop. The fresh entry always wins for a repository BOTH name -- it was
    # derived from the checkout as it is now, and `_merge_refs()` resolves the
    # same way -- so this can only extend.
    refs = [r for r in (previous.get("refs") or ())
            if isinstance(r, dict) and r.get("repository") not in _vouched_repositories(survivor)]
    if not carried and not bundles and not refs:
        return survivor
    if carried:
        # Replace the slot wholesale: a partial overwrite would leave the
        # fresh capture's `sha256` beside the recorded `path`, i.e. a pointer
        # that fails its own integrity check.
        survivor = {k: v for k, v in survivor.items() if k not in _PATCH_KEYS}
        survivor.update(carried)
    else:
        survivor = dict(survivor)
    if carried or bundles:
        survivor["notice"] = "NOT PUSHED"
    if displaced:
        survivor["patches"] = [{k: v for k, v in pointer.items() if v}
                               for pointer in displaced]
    elif carried:
        survivor.pop("patches", None)
    if bundles:
        survivor["bundles"] = list(survivor.get("bundles") or ()) + bundles
    if refs:
        survivor["refs"] = list(survivor.get("refs") or ()) + refs
    if survivor.get("bundles"):
        survivor["kind"] = "bundle"
    elif _patch_pointers(survivor):
        survivor["kind"] = "patch"
    return survivor


def _merge_refs(fresh, recorded):
    """One entry per repository, preferring the FRESHLY derived one.

    The carried entries seed `refs` and are re-added by the external merge on
    the `elif claimed:` arm, so a repository could be recorded twice -- and
    when the re-capture also derived a current ref for a repository the
    recorded survivor knew at a stale SHA, first-match resolution picked the
    stale one.
    """
    seen = {ref.get("repository") for ref in fresh if isinstance(ref, dict)}
    return list(fresh) + [ref for ref in recorded
                          if not isinstance(ref, dict) or ref.get("repository") not in seen]


def _record(conn, task_id, survivor, previous, *, retain_reason=None):
    """The ONLY writer of the survivor column -- and therefore the only place
    the non-shrink invariant can be enforced for every exit at once.

    `_unshrunk()` used to be applied at the call sites, and only on the
    `cleanup` pass. Three of `preserve()`'s exits write this row and two of
    them were unguarded: re-completing a card (`cleanup=False`) whose recorded
    patch covered a now-published repository, and the workspace-MISSING exit,
    which records the operator's `explicit` ref and dropped the recorded
    patch, bundles and other repositories' refs outright. The invariant is not
    "reclamation may not shrink the index" but "nothing may", so it belongs on
    the write, not on one caller's pass.
    """
    survivor = _unshrunk(previous, survivor)
    with kb.write_txn(conn):
        conn.execute(
            "INSERT INTO task_workspace_survivors(task_id, survivor) VALUES (?, ?) "
            "ON CONFLICT(task_id) DO UPDATE SET survivor = excluded.survivor, held_reason = NULL",
            (task_id, json.dumps(survivor)),
        )
        if survivor and survivor != previous:
            kb._append_event(conn, task_id, "workspace_survivor", survivor)
        if retain_reason:
            _hold_in_txn(conn, task_id, retain_reason)
    return survivor


_NO_PR_RE = re.compile(r"\bno[- ]pr\b", re.IGNORECASE)


# Only a worker's own upload is a delivered result: ``kanban_attach`` tags
# "agent"; dashboard/user inputs, "harness" and completion artifacts do not count.
_WORKER_UPLOADERS = frozenset({"worker", "agent"})


def _artifact_survivor(conn, task, metadata, workspace, bases, previous):
    """A no-PR dir/scratch card's attached artifact is its survivor (t_c061a2a7).

    A/B matrix cells are no-PR by design and forbid git; their result is an
    attachment. Only when the card declares no-PR (body or ``metadata.no_pr``),
    the workspace holds no repository and none was recorded at dispatch, and a
    worker-uploaded attachment exists. A repo workspace keeps the git refusal.
    """
    if task.workspace_kind not in ("dir", "scratch") or bases:
        return None
    if not ((metadata or {}).get("no_pr") or _NO_PR_RE.search(task.body or "")):
        return None
    if previous and previous.get("kind") not in (None, "artifact"):
        return None
    if _repos(workspace):
        return None
    artifacts = []
    for att in kb.list_attachments(conn, task.id):
        if att.uploaded_by not in _WORKER_UPLOADERS:
            continue
        path = Path(att.stored_path)
        if not path.is_file():
            continue
        artifacts.append({"path": str(path), "filename": att.filename,
                          "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                          "bytes": path.stat().st_size})
    return {"kind": "artifact", "artifacts": artifacts} if artifacts else None


def _hold_in_txn(conn, task_id, reason):
    """Write the hold into the caller's OPEN transaction; never commits (Prism ff7e3c99981d)."""
    conn.execute(
        "INSERT INTO task_workspace_survivors(task_id, held_reason) VALUES (?, ?) "
        "ON CONFLICT(task_id) DO UPDATE SET held_reason = excluded.held_reason",
        (task_id, reason),
    )
    kb._append_event(conn, task_id, "workspace_held", {"reason": reason})


def _hold(conn, task_id, reason):
    with kb.write_txn(conn):
        _hold_in_txn(conn, task_id, reason)
    _log.warning("Workspace HELD for task %s: %s", task_id, reason)


def _landed_claims(explicit):
    """True when every verified explicit claim is LANDED on its remote's default branch.

    A merged PR, a ``--survivor-ref`` proven reachable from the default branch,
    or superseded content already on main. An open PR or a bare branch tip is
    published but not landed, and keeps the nested refusal.
    """
    return bool(explicit) and all(
        ref.get("state") == "MERGED" or ref.get("reachable_from")
        or ref.get("corroborated_by") == "superseded-content"
        for ref in explicit.values()
    )


def _repository_present(workspace, key):
    """``key`` is a repository on disk, by the rule the ``missing`` branch uses.

    That branch's ``keys`` come from :func:`_walk` (a ``.git`` file or
    directory) plus :func:`_with_enclosing` for ``.``. A bare directory is not
    a repository: ``gone/`` left behind after ``gone/.git`` was removed is a
    vanished repository (Prism 8e6fc262130b on #2183).
    """
    path = workspace if key == "." else workspace / key
    if _is_repo_on_disk(path):
        return True
    return key == "." and bool(_with_enclosing(workspace, []))


def _bind_vanished(bases, workspace, explicit):
    """Explicit claims re-keyed to the vanished repositories they stand for.

    The nested shortcuts return before the ``missing = set(bases) - keys``
    branch, so they apply its rules here: every vanished repository needs a
    claim (Prism 2e98d07648a3 on #2175); an unqualified claim (key ``None``)
    stands for exactly one vanished repository and is RECORDED under it, not
    as ``.`` (Prism c7eccc58634e on #2183); a qualifier naming a repository
    still on disk is refused. With nothing vanished ``explicit`` is unchanged.
    """
    vanished = {key for key in bases if not _repository_present(workspace, key)}
    if not vanished:
        return explicit
    if None in explicit:
        if len(vanished) > 1 or len(explicit) != 1:
            raise SurvivorUnavailable(
                "survivor_unavailable: one operator survivor cannot vouch for multiple "
                f"missing repositories ({', '.join(sorted(vanished))}); qualify each claim "
                f"as <repository>=<claim>, e.g. {_qualified_hint(vanished)}"
            )
        return {next(iter(vanished)): explicit[None]}
    uncovered = vanished - set(explicit)
    if uncovered:
        raise SurvivorUnavailable(
            "survivor_unavailable: no operator survivor names the missing "
            f"repositories ({', '.join(sorted(uncovered))}); qualify each claim "
            f"as <repository>=<claim>, e.g. {_qualified_hint(uncovered)}"
        )
    intruding = set(explicit) - vanished
    if intruding:
        raise SurvivorUnavailable(
            "survivor_unavailable: operator survivors name repositories that are "
            f"still present ({', '.join(sorted(intruding))}); qualify only the "
            f"missing ones ({', '.join(sorted(vanished))})"
        )
    return explicit


def _nested_beside_landed(conn, task_id, metadata, evidence, explicit, previous,
                          workspace, nested, bases):
    """Complete on a landed explicit survivor; leave the nested repo to cleanup.

    The nested-repository refusal guards a capture that cannot be expressed as
    one patch, and a workspace deletion that would lose the inner repo's bytes.
    Neither applies to the COMPLETION when the operator named work the remote
    proves landed: nothing is captured or deleted here, and the cleanup pass
    (``cleanup=True``) still reaches this refusal and HOLDS the workspace
    (t_3d376252: t_3ecbb73d, merged hermes-home#5702, refused on
    ``repo/mainwt``, a linked worktree inside its own main checkout).
    """
    explicit = _bind_vanished(bases, workspace, explicit)
    log.warning(
        "kanban survivor: %s completes on a landed explicit survivor; nested repository "
        "%s is left for workspace recovery", task_id, nested.relative_to(workspace),
    )
    return _record(conn, task_id, _external(
        conn, task_id, metadata, evidence, (), explicit,
        discover=False, cleanup=False, previous=previous,
    ), previous)


def _follow_up_board(conn, card):
    """Where a ``--survivor-none`` follow-up card lives: ``""`` on this card's own board, the
    slug of the ONE other board holding it, or ``None`` when no board does (or it is ambiguous
    or a board is unreadable: never a guess). A follow-up is often minted on the board that owns
    the work, not the one the closing card sits on (pc-d96e13d5)."""
    if kb.get_task(conn, card):
        return ""
    try:
        return kb.board_of_task(card)
    except (kb.KanbanBoardDerivationError, OSError, sqlite3.Error):
        return None


def preserve(conn, task_id, metadata=None, *, cleanup=False, workspace=None,
             survivor_ref=None, survivor_pr=None, survivor_unbound=False, evidence=(),
             survivor_none=False, survivor_reason=None, content_survivor=None):
    """Return a verified survivor or None for non-code work; fail closed on doubt.

    ``content_survivor`` is a ref :func:`kanban_supersede_content.verify` already
    proved: the card's own PR content is on the default branch (t_8035c8af). It
    stands in for an operator ``--survivor-ref`` when none is given.

    Every live network probe of the call shares ONE deadline (`_PROBE_BUDGET`),
    so a complete stays under the 420 s tool ceiling however many repositories
    and remotes the workspace holds. A nested call keeps the outer deadline.
    """
    end = time.monotonic() + _probe_budget()
    outer = _probe_deadline.get()
    token = _probe_deadline.set(end if outer is None else min(end, outer))
    # One live-probe pool per call, joined on exit: an abandoned probe thread
    # must not hold a CLI `complete` open after the call returned.
    pool = None
    if _probe_pool.get() is None:
        pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=_LIVE_PROBE_WORKERS, thread_name_prefix="kanban-live-probe")
    pool_token = _probe_pool.set(pool) if pool is not None else None
    try:
        return _preserve(conn, task_id, metadata, cleanup=cleanup, workspace=workspace,
                         survivor_ref=survivor_ref, survivor_pr=survivor_pr,
                         survivor_unbound=survivor_unbound, evidence=evidence,
                         survivor_none=survivor_none, survivor_reason=survivor_reason,
                         content_survivor=content_survivor)
    finally:
        if pool is not None:
            _probe_pool.reset(pool_token)
            pool.shutdown(wait=True, cancel_futures=True)
        _probe_deadline.reset(token)


def _preserve(conn, task_id, metadata=None, *, cleanup=False, workspace=None,
              survivor_ref=None, survivor_pr=None, survivor_unbound=False, evidence=(),
              survivor_none=False, survivor_reason=None, content_survivor=None):
    """`preserve`'s body, run inside its probe deadline."""
    from hermes_cli.kanban_delegations_board import conn_is_delegations

    _STATUS_CACHE.clear()   # the residue status read lives for ONE preserve call, never across completions
    _STAT_CACHE.clear()
    if conn_is_delegations(conn) and not cleanup:
        # A background unit's card works IN the session's cwd (a user's tree, often a home dir);
        # its output is the delegation registry record, never the directory's bytes.
        return None
    try:
        bases, held, previous = _state(conn, task_id)
        if not isinstance(bases, dict) or not (previous is None or isinstance(previous, dict)):
            raise TypeError("survivor row is not a JSON object")
    except (ValueError, TypeError) as exc:
        # The row is read BEFORE the main try below, so its malformed-record
        # backstop cannot see a partially written `bases`/`survivor` value
        # (JSONDecodeError) or a non-object one (AttributeError on `.get`):
        # the workspace was retained but with no `held_reason` and no
        # `workspace_held` event (FleetReview #1034). Same HOLD, same reason.
        _log.exception("kanban survivor: unreadable recovery state for %s", task_id)
        reason = ("survivor_unavailable: recorded survivor state is malformed "
                  f"({type(exc).__name__}); repair the row or recover the workspace by hand")
        _hold(conn, task_id, reason)
        raise _refusal(reason) from exc
    if cleanup and held:
        raise SurvivorUnavailable(held)
    if cleanup and previous and previous.get("kind") == "none":
        # A no-ref close records a deployment assertion, not a durable copy of
        # workspace bytes. The automatic completion cleanup has no authority to
        # discard them, even when there was no changed_files claim.
        raise SurvivorUnavailable("survivor_unavailable: survivor-none cannot authorize workspace deletion")
    stage = "task lookup"
    try:
        task = kb.get_task(conn, task_id)
        if task is None:
            raise SurvivorUnavailable("survivor_unavailable: task missing")
        if survivor_none:
            if cleanup:
                raise SurvivorUnavailable("survivor_unavailable: survivor-none is not reusable for workspace deletion")
            if survivor_ref or survivor_pr or survivor_unbound:
                raise SurvivorUnavailable("survivor_unavailable: survivor-none cannot be mixed with remote claims")
            reason = (survivor_reason or "").strip()
            followups = re.findall(r"\bt_[0-9a-f]{8}\b", reason)
            follow_board = _follow_up_board(conn, followups[0]) if len(followups) == 1 else None
            if not reason or follow_board is None:
                raise SurvivorUnavailable(
                    "survivor_unavailable: survivor-none needs a reason naming one existing follow-up "
                    "card (on any board, e.g. 'follow-up <board>:t_xxxxxxxx')")
            none = {"kind": "none", "reason": reason, "follow_up_card": followups[0]}
            if follow_board:
                none["follow_up_board"] = follow_board
            return _record(conn, task_id, none, previous)
        stage = "remote survivor verification"
        explicit = _verified_explicit(task_id, survivor_ref, survivor_pr,
                                      unbound=survivor_unbound)
        if not explicit and content_survivor and not cleanup:
            explicit = {None: dict(content_survivor)}
        if explicit and task.workspace_kind == "dir" and not cleanup:
            # A shared directory is NEVER removed at completion. Its other
            # repositories (including ignored review worktrees) belong to
            # other cards, not this claim. Capture them neither as this card's
            # evidence nor as a reason to veto a verified external survivor.
            # The cleanup=True path still inspects every byte before deletion.
            return _record(conn, task_id, _external(
                conn, task_id, metadata, evidence, (), explicit,
                discover=False, cleanup=False, previous=previous,
            ), previous)
        claimed = bool((metadata or {}).get("changed_files"))
        # Review approval often has no new changed_files: inherit the implementer's claim.
        claimed = claimed or any(
            bool(json.loads(r[0]).get("changed_files"))
            for r in conn.execute("SELECT metadata FROM task_runs WHERE task_id = ? AND metadata IS NOT NULL", (task_id,))
        )
        workspace = Path(workspace or task.workspace_path) if workspace or task.workspace_path else None
        if workspace is None or not workspace.is_dir():
            external = _external(conn, task_id, metadata, evidence, (), explicit,
                                 discover=bool(bases or claimed), cleanup=cleanup, previous=previous)
            if external:
                return _record(conn, task_id, external, previous)
            if cleanup or bases or claimed:
                raise SurvivorUnavailable(
                    "survivor_unavailable: workspace missing and no verifiable external "
                    f"survivor; {_ext.HINT}"
                )
            return None
        workspace = workspace.resolve(strict=True)
        orphans = _replaced_orphans(workspace, bases)
        if orphans:
            # Placed ahead of EVERY exit -- landed, ordinary capture, and the
            # reclamation relaxation -- because each of them would otherwise
            # certify the replacement repository and hand the old identity's
            # ignored bytes to the reaper. No operator claim is accepted here:
            # a ref for the OLD repository cannot vouch for files that exist
            # only on this disk. The remedy is to resolve the bytes.
            detail = "; ".join(f"{key}: {', '.join(names[:5])}" + (" ..." if len(names) > 5 else "")
                               for key, names in orphans.items())
            raise SurvivorUnavailable(
                "survivor_unavailable: recorded repository replaced in place no longer holds "
                f"its dispatch commit and ignores files no survivor captures ({detail}); "
                "commit them to the replacement or remove them, then complete again"
            )
        artifact = None if cleanup or explicit else _artifact_survivor(
            conn, task, metadata, workspace, bases, previous)
        if artifact:
            return _record(conn, task_id, artifact, previous)
        landed = (metadata or {}).get("landed")
        if cleanup and not landed and previous and previous.get("kind") == "landed":
            # Revalidate the recorded live commits before removing the workspace.
            landed = _recorded_landed_claims(previous)
        if landed:
            if not isinstance(landed, list):
                raise SurvivorUnavailable("survivor_unavailable: landed must be a list")
            survivor = {"kind": "landed", "landed": _verify_landed(landed, workspace)}
            present = {entry["repository"] for claim in survivor["landed"]
                       for entry in claim["workspace_repositories"]}
            missing = set(bases) - present
            if missing:
                # A landed commit binds only repositories still on disk. A
                # replacement root can ignore the files of a vanished child
                # repository and appear clean while its work is still here.
                refs = {}
                if cleanup and _reusable(previous):
                    refs = {ref["repository"]: ref for ref in _recorded_refs(previous)
                            if isinstance(ref, dict) and ref.get("repository") in missing}
                if explicit:
                    if None in explicit:
                        if len(missing) != 1 or len(explicit) != 1:
                            raise SurvivorUnavailable(
                                "survivor_unavailable: qualify each missing repository survivor"
                            )
                        explicit = {next(iter(missing)): explicit[None]}
                    if set(explicit) - missing:
                        raise SurvivorUnavailable(
                            "survivor_unavailable: operator survivors name repositories still present"
                        )
                    refs.update({key: dict(ref, repository=key) for key, ref in explicit.items()})
                if missing - refs.keys():
                    raise SurvivorUnavailable(
                        f"survivor_unavailable: recorded repository missing; {_ext.HINT}"
                    )
                survivor["refs"] = [refs[key] for key in sorted(missing)]
            survivor["sidecar"] = _store(
                conn, task_id, "implementation.json",
                json.dumps(survivor, sort_keys=True).encode(), "application/json",
            )["path"]
            return _record(conn, task_id, survivor, previous)
        # Git's registries answer "is there a nested repository here" in O(refs).
        # For the `dir`-workspace-rooted-at-a-home shape this is the whole fix:
        # that tree ALWAYS reaches the nested-repository refusal below, so the
        # walk spent 227 s (measured on ~/.hermes: 850,853 directories) deriving
        # a verdict Git could state in 1.2 s. Asking first turns a silent hang
        # into an immediate, legible refusal.
        #
        # Only a positive short-circuits: the absence of a registered nested
        # repo proves nothing (a hand-made clone is in neither registry), so
        # that case falls through to the bounded walk exactly as before.
        stage = "registered nested repository scan"
        foreign = None
        if task.workspace_kind == "dir" and not cleanup:
            changed = list((metadata or {}).get("changed_files") or ())
            for (raw,) in conn.execute("SELECT metadata FROM task_runs WHERE task_id = ? "
                                       "AND metadata IS NOT NULL", (task_id,)):
                changed.extend(json.loads(raw).get("changed_files") or ())
            foreign = _ForeignNested(conn, task, workspace,
                                     [c for c in changed if isinstance(c, str)])
        prune = foreign.prune if foreign else None
        registered = _registered_nested(workspace)
        if foreign:
            registered = [path for path in registered if not foreign.foreign(path)]
        pins = {}
        registered = _drop_pinned_submodules(registered, lambda _path: workspace, pins)
        if registered and not cleanup and _landed_claims(explicit):
            return _nested_beside_landed(conn, task_id, metadata, evidence, explicit,
                                         previous, workspace, registered[0], bases)
        if registered:
            raise SurvivorUnavailable(
                "survivor_unavailable: nested repository requires separate recovery "
                f"({str(registered[0].relative_to(workspace))})"
            )
        stage = "_repos workspace scan"
        repos = _dir_repos(workspace, foreign, bases) if foreign else _repos(workspace)
        if foreign:
            repos = [repo for repo in repos if not foreign.foreign(repo)]
            if foreign.skipped:
                log.warning(
                    "kanban survivor: %s skipped %d nested path(s) owned by other cards: %s",
                    task_id, len(foreign.skipped),
                    ", ".join(f"{p.relative_to(workspace)} ({o})"
                              for p, o in list(foreign.skipped.items())[:5]),
                )
        # A clean submodule pinned by its nearest enclosing repository adds no
        # bytes that repository's survivor does not already name (t_adf672fb).
        repos = _drop_pinned_submodules(repos, lambda repo: max(
            (other for other in repos if other != repo and repo.is_relative_to(other)),
            key=lambda other: len(other.parts), default=None), pins)
        stage = "pinned submodule retention check"
        unretained = _unretained_pins(pins, workspace)
        nested = next((a for a in repos for b in repos if a != b and a.is_relative_to(b)), None)
        if nested is not None and not cleanup and _landed_claims(explicit):
            return _nested_beside_landed(conn, task_id, metadata, evidence, explicit,
                                         previous, workspace, nested, bases)
        if nested is not None:
            # A patch cannot add a gitlink and files below the same path.
            raise SurvivorUnavailable("survivor_unavailable: nested repository requires separate recovery")
        if cleanup:
            stage = "residue nested repository scan"
            for repo in repos:
                inner = _residue_nested_repo(repo)
                if inner is not None:
                    raise SurvivorUnavailable(
                        "survivor_unavailable: nested repository requires separate recovery "
                        f"({str((repo / inner).relative_to(workspace))})")
        keys = {str(r.relative_to(workspace)) for r in repos}
        carried, carried_bundles = [], []
        missing = set(bases) - keys
        if cleanup:
            # Reclamation is not a second chance to re-derive evidence. The
            # survivor recorded at completion is NEWER and better than the
            # checkout that has since vanished, and `bases` is never rewritten
            # on success -- so re-running this check on the cleanup pass
            # re-raised on a claim that had already been honoured, and `_hold()`
            # overwrote the `held_reason` `_record()` had just cleared. A card
            # completed via a verified `--survivor-pr` was left `done` and
            # permanently HELD, citing the very remedy the operator had used.
            #
            # Key the carry-forward on what the RECORDED survivor vouches for
            # and disk no longer holds, not on `bases`. The re-capture below can
            # only see repositories that still exist and `_record()` overwrites
            # the row with exactly what it captured, so anything absent is
            # dropped from the recovery index unless carried across -- and
            # `bases` is written once, before dispatch, so it does not know
            # about a repository the worker cloned afterwards.
            # A dropped pin is ON DISK; its recorded pin bundle is re-cut below.
            absent = (_vouched_repositories(previous) - keys
                      - {str(path.relative_to(workspace)) for path in pins})
            # Coverage by an UNBOUND ref alone is not delete authority: it
            # authorised the completion that recorded it and nothing more (see
            # `_reusable`, `_authoritative_repositories`). Without this the
            # same-call cleanup after an unbound completion `rmtree`d the
            # vanished repository's ignored bytes.
            unbound_only = absent - _authoritative_repositories(previous)
            if unbound_only:
                raise SurvivorUnavailable(
                    "survivor_unavailable: missing repositories "
                    f"({', '.join(sorted(unbound_only))}) are vouched for only by an unbound "
                    "operator survivor, which authorises one completion, not reclamation; "
                    "re-assert a survivor bound to the card or recover the files by hand"
                )
            # `missing <= absent` is the coverage test: every repository `bases`
            # says vanished must be one the recorded survivor actually accounts
            # for. A survivor vouching for some OTHER repository buys nothing.
            if absent and missing <= absent:
                if _loose_files(workspace, repos):
                    # The relaxation may honour a satisfied claim; it may never
                    # buy a delete for evidence no survivor covers. On a PARTIAL
                    # loss the surviving repos resolve their own refs and the
                    # capture returns before the `elif claimed:` arm below --
                    # the one and only other `_loose_files()` call site -- so the
                    # guard has to be applied on THIS exit too, or reclamation
                    # `rmtree`s loose files that previously forced a HOLD.
                    raise SurvivorUnavailable(
                        "survivor_unavailable: workspace holds files outside any repository "
                        f"that no inferred survivor vouches for; {_ext.HINT}"
                    )
                if repos:
                    # Same reason as the explicit branch below: on a PARTIAL
                    # loss the surviving repos would satisfy the completion on
                    # their own and silently drop the recorded survivor for the
                    # one that is gone. A bundle vouches just as a ref does
                    # (see `_vouched_repositories`), so it must be carried too
                    # -- otherwise `_record()` rewrites the row as `kind: ref`
                    # for a repo whose only unpushed history is that bundle.
                    # With NO repo left the `elif claimed:` arm reinstates the
                    # whole recorded survivor on its own; seeding here too would
                    # record a second copy of every carried entry.
                    carried = [ref for ref in (previous or {}).get("refs") or ()
                               if isinstance(ref, dict) and ref.get("repository") in absent]
                    carried_bundles = [b for b in (previous or {}).get("bundles") or ()
                                       if isinstance(b, dict) and b.get("repository") in absent]
                missing = set()
                # `bases` still attests that code work was expected here. Keep
                # the claim so an empty in-tree capture routes through the
                # `_loose_files()` guard below rather than the silent
                # no-survivor `else` -- which would both erase the recorded
                # survivor and hand loose, unvouched evidence to the reaper.
                claimed = True
        if missing:
            # The repository recorded at dispatch is gone while the directory
            # survived (a reaped clone leaving evidence behind). Without an
            # operator survivor this must stay fail-closed: it is what protects
            # unpushed implementation work. But the workspace-MISSING branch
            # above already treats a remote-verified `--survivor-pr`/`ref` as
            # authority, and an operator-named, remote-verified survivor is
            # strictly better evidence than the checkout we lost -- so consult
            # it here too, or this state has no reachable remedy at all.
            if not explicit:
                raise SurvivorUnavailable(
                    f"survivor_unavailable: recorded repository missing; {_ext.HINT}"
                )
            uncovered = missing - set(explicit)
            if None in explicit:
                # The historical unqualified shape names exactly one remote, so
                # it can only stand for a single lost repository. Stamping it
                # onto each of them would record provenance that is false for
                # all but one -- the same recovery-index corruption as dropping
                # an entry, written deliberately.
                if len(missing) > 1:
                    raise SurvivorUnavailable(
                        "survivor_unavailable: one operator survivor cannot vouch for multiple "
                        f"missing repositories ({', '.join(sorted(missing))}); qualify each claim "
                        f"as <repository>=<claim>, e.g. {_qualified_hint(missing)}"
                    )
                explicit = {sorted(missing)[0]: explicit[None]}
            else:
                if uncovered:
                    # Qualified claims are per-repository provenance: every vanished
                    # repository needs its own, or the claim is incomplete and the
                    # uncovered ones would be silently dropped from the index.
                    raise SurvivorUnavailable(
                        "survivor_unavailable: no operator survivor names the missing "
                        f"repositories ({', '.join(sorted(uncovered))}); qualify each claim "
                        f"as <repository>=<claim>, e.g. {_qualified_hint(uncovered)}"
                    )
                # ...and the converse, which the coverage test alone does not
                # catch: a qualifier naming a repository that is STILL on disk
                # (a plausible reading of the "qualify every claim" remedy the
                # refusals above print). `carried` stamps every key in
                # `explicit`, so the capture loop would then derive its own ref
                # for that repo and record TWO contradictory provenances for
                # it -- and this exit does not pass through `_merge_refs()`.
                # An operator claim is authority about a repository we LOST; it
                # is not a licence to overwrite one we can still read.
                intruding = set(explicit) - missing
                if intruding:
                    raise SurvivorUnavailable(
                        "survivor_unavailable: operator survivors name repositories that are "
                        f"still present ({', '.join(sorted(intruding))}); qualify only the "
                        f"missing ones ({', '.join(sorted(missing))})"
                    )
            # A vanished recorded repository is an unmet claim. Force the
            # external path below so the verified survivor is actually recorded,
            # and so failing to produce one still HOLDS rather than completing
            # with no survivor at all. `carried` additionally puts it onto
            # the in-tree paths: when only SOME recorded repos vanished, the
            # survivors of the rest would otherwise satisfy the completion on
            # their own and silently drop the operator's ref for the lost one.
            claimed = True
            if repos:
                # Only a PARTIAL loss needs this. With no repo left at all the
                # external path below records `explicit` on its own; seeding it
                # here too would duplicate the ref.
                carried = [dict(ref, repository=key) for key, ref in sorted(explicit.items())]
        # A bound, explicitly named merge proves delivery, not the contents of
        # a surviving checkout. Prefer the normal ref/patch proof, but do not
        # pack that checkout's entire history just to close the card. Limit the
        # fallback to one present repository with no competing recovery claims.
        merge = explicit.get(None) if survivor_pr and len(explicit) == 1 else None
        retain_unbased_history = (not cleanup and len(repos) == 1 and not missing
                                  and merge is not None and merge.get("state") == "MERGED"
                                  and not merge.get("unbound"))
        patches, refs, bundles, repositories = [], list(carried), list(carried_bundles), []
        for repo in repos:
            key = str(repo.relative_to(workspace))
            stage = f"capture repository {key}"
            stub_ref = _dead_stub_survivor(repo, workspace, (bases or {}).get(key))
            if stub_ref:
                # Dead linked-worktree stub (git exits 128 in it) whose files
                # are exactly a commit a durable remote holds: a ref survivor.
                refs.append(dict(stub_ref, repository=key))
                continue
            try:
                ref, base, data = _capture(repo, key, workspace, (bases or {}).get(key),
                                           retain_unbased_history=retain_unbased_history)
                if (ref, base, data) == (None, None, None):
                    # Publish the hold with the PR evidence: local cleanup must
                    # not try to recapture or delete the retained workspace.
                    return _record(conn, task_id, {"kind": "ref", "refs": [dict(merge, repository=key)]},
                                   previous, retain_reason="survivor_unavailable: workspace retained after "
                                   "merged PR close; no verified base for local history")
                irreversible = False
                if base is not None and data and len(data) > kb.KANBAN_ATTACHMENT_MAX_BYTES:
                    # Only deleted-file preimages are dropped, and those are
                    # derivable from the published ``base`` (see ``_snapshot``).
                    # Still over the limit means real new bytes: ``_store``
                    # refuses below, fail-closed.
                    stage = f"irreversible-delete recut of repository {key}"
                    data = _snapshot(repo, base, "" if key == "." else key + "/",
                                     irreversible_delete=True)
                    irreversible = True
            except SurvivorUnavailable as exc:
                # Every object-reading step above (`status`, `diff`, and
                # `_snapshot`'s `git bundle` inside pack-objects) raises the
                # bare constant. Classify it before it escapes: if this repo's
                # store is broken, say WHICH repo, WHICH lender and what to do.
                # Anything else re-raises unchanged.
                _explain_dead_worktree_stub(repo, key, bases)
                _explain_broken_object_store(repo, key, workspace, bases)
                if not isinstance(exc, _BoundaryUnproven):
                    # `fetch --unshallow` cannot restore a boundary the remote lost.
                    _explain_shallow(repo, key, str(exc))
                raise
            if ref:
                refs.append(dict(ref, repository=key))
                continue
            if data and len(data) > kb.KANBAN_ATTACHMENT_MAX_BYTES:
                # Store the artifact REF, not the body (t_f1c86daf): the same bytes the
                # bundle/patch would hold, pushed as one commit and read back from the
                # remote. Only when that fails does the size refusal below stand.
                stage = f"oversize survivor push of repository {key}"
                pushed, why = _push_oversize(repo, key, task_id, workspace)
                if pushed is None:
                    raise SurvivorUnavailable(
                        "survivor_unavailable: implementation artifact exceeds attachment limit "
                        f"({len(data)} > {kb.KANBAN_ATTACHMENT_MAX_BYTES} bytes, repository {key}) "
                        f"and the survivor push failed: {why}"
                    )
                refs.append(dict(pushed, repository=key))
                continue
            if base is None:
                name = f"implementation-{len(bundles)}.bundle"
                bundle = _store(conn, task_id, name, data, "application/x-git-bundle")
                bundles.append(dict(bundle, repository=key))
            elif data:
                header = (f"# kanban repository={json.dumps(key)} base={base}"
                          f"{' irreversible-delete=1' if irreversible else ''}\n").encode()
                patches.append(header + data)
            entry = {"repository": key, "base_sha": base}
            if irreversible:
                # Recorded so a recoverer knows deleted-file preimages were
                # omitted as derivable from `base_sha`, not lost.
                entry["irreversible_delete"] = True
            repositories.append(entry)
        for path, sha in sorted(unretained.items()):
            # A pin no live remote head holds: its objects ride in the survivor.
            key = str(path.relative_to(workspace))
            stage = f"pinned submodule bundle {key}"
            name = f"implementation-{len(bundles)}.bundle"
            bundle = _store(conn, task_id, name, _pin_bundle(path, workspace), "application/x-git-bundle")
            bundles.append(dict(bundle, repository=key, pinned_sha=sha))
        if repos and not bundles and len(refs) == len(repos) + len(carried):
            survivor = {"kind": "ref", "refs": refs}
            if any(ref.get("matched_by") == "canonical" for ref in refs):
                survivor["sidecar"] = _store(
                    conn, task_id, "implementation.json",
                    json.dumps(survivor, sort_keys=True).encode(), "application/json",
                )["path"]
        elif patches or bundles:
            data = b"".join(patches)
            survivor = {"kind": "bundle" if bundles else "patch", "notice": "NOT PUSHED",
                        "bundles": bundles, "refs": refs}
            if explicit:
                # A verified explicit claim (e.g. a squash-merged PR) is the
                # implementation's provenance; the captured bytes are only the
                # workspace's residual delta. Persist the claim instead of
                # dropping it, and do not label landed work "NOT PUSHED"
                # (Argus r1 F5: t_fc150853 closed as refs:[] + NOT PUSHED
                # although #195 had verified as merged deb2603).
                survivor["claims"] = [dict(ref, repository=key or ".")
                                      for key, ref in sorted(explicit.items(), key=lambda i: i[0] or "")]
                survivor["notice"] = "WORKSPACE DELTA CAPTURED; implementation landed per verified claim"
            if patches:
                survivor.update(_store(conn, task_id, "implementation.patch", data, "text/x-patch"))
            manifest = dict(survivor, repositories=repositories)
            sidecar = _store(conn, task_id, "implementation.json",
                             json.dumps(manifest, sort_keys=True).encode(), "application/json")
            survivor["sidecar"] = sidecar["path"]
        elif claimed:
            # Nothing in-tree to capture: the survivor must live elsewhere. An
            # inferred one vouches only for the repositories it came from, so
            # files beside them make the inference worthless -- HOLD instead.
            loose = _loose_files(workspace, repos, prune) if prune else _loose_files(workspace, repos)
            external = _external(conn, task_id, metadata, evidence, _remote_urls(repos), explicit,
                                 discover=not loose, cleanup=cleanup, previous=None if loose else previous)
            if external:
                # A `kind: "bundle"` row often carries no `refs` key at all --
                # unpushed history lives only in `bundles` -- and `KeyError` is
                # not in this function's `except` tuple, so it would escape
                # past `_hold()` and skip the fail-closed contract entirely.
                merged = dict(external, refs=_merge_refs(refs, external.get("refs") or []))
                return _record(conn, task_id, merged, previous)
            if loose:
                raise SurvivorUnavailable(
                    "survivor_unavailable: workspace holds files outside any repository that "
                    f"no inferred survivor vouches for; {_ext.HINT}"
                )
            raise SurvivorUnavailable(
                "survivor_unavailable: empty patch despite claimed code changes and no "
                f"verifiable external survivor; {_ext.HINT}"
            )
        else:
            # Nothing in-tree, nothing claimed. With no survivor ever recorded
            # that is genuinely non-code work and None is correct. Otherwise it
            # is not, on EITHER pass: `_record()` does `SET survivor =
            # excluded.survivor`, so writing None here erases a recovery index
            # a previous completion already published and returns a
            # survivor-less verdict that lets the caller `rmtree` the
            # directory. Reclamation was guarded; the completion pass was not,
            # and it is reachable -- re-complete a card whose workspace was
            # missing (empty `bases`, `claimed` False, the dir since re-created
            # empty) and the external ref that is the only pointer to that work
            # became JSON `null` while `held_reason` was cleared. The invariant
            # is not "reclamation may not shrink the index" but "nothing may".
            survivor = previous
        stage = "record survivor"
        return _record(conn, task_id, survivor, previous)
    except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError) as exc:
        reason = (str(exc) if isinstance(exc, SurvivorUnavailable) else
                  f"survivor_unavailable: capture failed at {stage}: "
                  f"{type(exc).__name__}: {_ext.redact(str(exc))}")
        # `reason` is what gets PERSISTED (held_reason + a workspace_held event
        # kanban_show replays to workers), so it must stay hint-free. The hint
        # rides the re-raised exception instead, for the CLI to render.
        _hold(conn, task_id, reason)
        raise _refusal(reason, hint=bool(getattr(exc, "override_hint", ""))) from exc
    except (TypeError, KeyError, AttributeError, IndexError) as exc:
        # Backstop for the malformed-record class. `previous` and `bases` are
        # persisted JSON that this function indexes in many places; a shape
        # nobody validated (hand-edited, partially written, legacy) raises one
        # of these, which the tuple above does not name. Escaping here left the
        # workspace retained but the card's recovery state SILENT -- no
        # `held_reason`, no `workspace_held` event (Argus r4 P10/P12, #924).
        # Doubt fails closed: HOLD with a persisted reason, keep the traceback
        # in the log for whoever repairs the row.
        _log.exception("kanban survivor: unreadable recovery state for %s", task_id)
        reason = ("survivor_unavailable: recorded survivor state is malformed "
                  f"({type(exc).__name__}); repair the row or recover the workspace by hand")
        _hold(conn, task_id, reason)
        raise _refusal(reason) from exc


# "Does this clone hold commits no remote has?" (t_19c48fb7). ONE source, exec'd here for local callers
# (kanban_reclaim) and spliced into _REMOTE_PROOF for the ssh probe. Unpushed BRANCH commits (plus any
# `extra` revs, e.g. HEAD) are stranded. A tag is stranded only when its commit is off every remote AND
# the remote does not advertise that same tag: `rev-list --tags --not --remotes` alone read a clean
# clone as stranded whenever origin carries a tag on no branch (courierwatch-v1, port_stranded on
# t_6e7909d1/t_a982e7eb). `git(d,*args)->str` must raise on failure: unreadable remote tags = unknown,
# and the caller holds, never "clean". Returns the stranded reason or ''.
_STRANDED_SRC = r'''
def stranded(git,d,extra=()):
 if git(d,'rev-list','--branches',*extra,'--not','--remotes').strip(): return 'local commits not on any remote'
 if not git(d,'rev-list','--tags','--not','--remotes').strip(): return ''
 seen=set()
 for r in git(d,'remote').split():
  try: seen|={tuple(l.split('\t')) for l in git(d,'ls-remote','--tags',r).splitlines()}
  except Exception: raise RuntimeError('remote tags unreadable: stranded work unknown')
 own=[n for s,n in (l.split(' ',1) for l in git(d,'for-each-ref','--format=%(objectname) %(refname)','refs/tags').splitlines()) if (s,n) not in seen]
 if own and git(d,'rev-list',*own,'--not','--remotes').strip(): return 'local commits not on any remote'
 return ''
'''
exec(_STRANDED_SRC)


# The remote deleter's proof, shipped as ONE argv over ssh. Linux caps one argv string at MAX_ARG_STRLEN
# (128 KiB); the test pins it < 8 KB so it stays reviewable (t_f47e4e3f: a 64 KB argv ran on ace-media, ci-box and
# fleet-nas; the fleet-nas seccomp note is middlewared's cron exec filter, not an argv length limit).
# Only independently durable CLEAN repositories (or an empty dir) may be removed remotely. Untracked
# scratch/dirty work is held, never mistaken for the Studio's empty copy of the same path. Dirt that is
# all residue (R/F == _RESIDUE_DIRS/_RESIDUE_FILES, untracked or ignored, no hidden-edit flag) is clean.
# HEAD durability (t_3af8cae9, t_f47e4e3f): the clone must have no alternates, grafts, refs/replace, shallow file
# or partial-clone setting, and EVERY remote's effective url must be GitHub (G; never shallow, cannot borrow this
# clone's objects), else held unsupported:<shape> before either answer. Then HEAD is durable when it is an
# advertised tip, or an ancestor of one: first the advertised heads already in this clone (no fetch), then the
# remote's HEAD, then the remaining heads (hermes-home advertises ~1,200; fetching them all cost 6 s of 12).
# Refuse, don't model: those shapes change what rev-list calls an ancestor (Prism 4ad6b4e63f59, 051b2f1f71e3).
# A refs/replace ref holds even at an exact tip: its target may live only here (Prism b6d2f9d152e3).
_REMOTE_PROOF = r'''import os,sys,subprocess,shutil,fnmatch,re
os.environ['GIT_NO_REPLACE_OBJECTS']='1'
G=('https://github.com/','git@github.com:','ssh://git@github.com/');U='HEAD durability unknown'
from pathlib import Path
E=RuntimeError
R=("__pycache__", ".pytest_cache", ".venv", "node_modules", ".mypy_cache", ".ruff_cache")
F=("*.pyc", ".coverage")
p=Path(sys.argv[1])
if not p.is_absolute() or str(p.resolve())!=str(p) or p.is_symlink(): sys.exit(12)
if not p.exists(): sys.exit(0)
def git(repo,*args,i=None):
 r=subprocess.run(['git','-C',str(repo),*args],capture_output=True,timeout=12,input=(i or '').encode())
 if r.returncode:raise E('git proof failed')
 return r.stdout.decode('utf-8','surrogateescape')
'''+_STRANDED_SRC+r'''def durable(d,sha):
 e=lambda x:(d/git(d,'rev-parse','--git-path',x).strip()).exists()
 for k,t in('alternates',e('objects/info/alternates')),('grafts',e('info/grafts')),('shallow',e('shallow')),('partial_clone',re.search(r'partialclone=.|\.promisor=(true|yes|on|1)$',git(d,'config','-l').lower(),re.M)):
  if t:raise E('unsupported:'+k)
 n=git(d,'remote').split();w=''
 for r in n:
  if not git(d,'ls-remote','--get-url',r).startswith(G):raise E('unsupported:remote_not_github')
 for r in n:
  try:
   a=[l.split('\t')for l in git(d,'ls-remote',r).splitlines()]
   if any(s==sha for s,_ in a):return 1
   m=[s for s,x in a if x.startswith('refs/heads/')]
   k={l.split()[0]for l in git(d,'cat-file','--batch-check',i=''.join(s+'\n'for s in m)).splitlines()if l.split()[1:2]==['commit']}
   c=0
   for t in([],[s for s,x in a if x=='HEAD'],m):
    t=sorted(set(t)-k)
    if t:git(d,'fetch','-q','--no-tags','--no-write-fetch-head',r,*t);k|=set(t)
    elif c:continue
    c=1
    if k and git(d,'rev-list','--count','--stdin',i=sha+'\n'+''.join('^'+s+'\n'for s in k))=='0\n':return 1
  except Exception:w=U
 if w:raise E(w)
def res(s):
 q=[x for x in s.rstrip('/').split('/') if x]
 ds=q if s.endswith('/') else q[:-1]
 return bool(q) and (any(x in R for x in ds) or (not s.endswith('/') and any(fnmatch.fnmatchcase(q[-1],f) for f in F)))
def bad(e):
 raise e
seen=set()
def h(d):
 roots=[x for x in (d,*d.parents) if x.name in R]
 if not roots or roots[-1] in seen: return False
 root=roots[-1]
 for _,a,b in os.walk(root,onerror=bad):
  if '.git' in a or '.git' in b or ('HEAD' in b and 'objects' in a and 'refs' in a): return True
 seen.add(root)
 return False
def prove(d):
 g=d/'.git'
 if g.is_symlink() or g.exists():
  if g.is_symlink() or g.is_file():raise E('registered worktree or redirected .git requires git worktree remove')
  st=[r for r in git(d,'status','--porcelain=v1','-z','--untracked-files=all','--ignored','--ignore-submodules=none').split('\0') if r]
  if st and not all(r[:2] in('??','!!') and res(r[3:]) and not h(d/r[3:]) for r in st):raise E('dirty, ignored or untracked work')
  if any(r[:1]=='S' or r[:1].islower() for r in git(d,'ls-files','-v','-z').split('\0') if len(r)>2):raise E('skip-worktree or assume-unchanged files')
  if git(d,'stash','list'):raise E('stashes')
  if git(d,'for-each-ref','refs/replace'):raise E('unsupported:replace_refs')
  w=stranded(git,d)
  if w:raise E(w)
  if not durable(d,git(d,'rev-parse','HEAD').strip()):raise E('HEAD has no independently durable ref')
  return
 for f in d.iterdir():
  if f.is_symlink() or not f.is_dir():raise E('unpreserved scratch files')
  prove(f)
try:
 prove(p)
 if sys.argv[2:]==['check']:
  print(git(p,'rev-parse','HEAD').strip() if (p/'.git').is_dir() else '')
  sys.exit(0)
 shutil.rmtree(p)
 print('removed')
except Exception as e:
 print(str(e),file=sys.stderr); sys.exit(13)
'''


def remove_workspace_dir(conn, task_id, path, *, worktree_root=None, board=False, remote_host=None,
                         reclaimed=None):
    """The only Kanban directory deleter: inspect the exact target, then remove.

    Board hard-delete may remove only empty workspace/attachment storage. Archive
    a board with retained work instead: deleting its recovery artifacts would
    defeat survivorship. Linked worktrees retain Git's no-force dirty check.

    ``reclaimed`` (t_83c38f7b) is a capture :mod:`hermes_cli.kanban_reclaim` stored and verified as
    attachments on a done card. It stands in for the survivor proof: the tree is re-planned and must
    still match the capture's fingerprint, the survivor row records ``reclaimed:<attachment id>``,
    and one ``workspace_reclaimed`` event names the attachments and the bytes freed.
    """
    _STATUS_CACHE.clear()   # fresh status for this deletion decision (see _status_records)
    _STAT_CACHE.clear()
    try:
        if reclaimed is not None:
            from hermes_cli import kanban_reclaim
            if conn is None or remote_host is not None or worktree_root is not None or board:
                raise SurvivorUnavailable("survivor_unavailable: reclaim held (needs a local scratch tree "
                                          "and a task connection)")
            workspace = Path(path).expanduser().resolve(strict=True)
            if _attachment_dir(conn, task_id).resolve().is_relative_to(workspace):  # noqa: root-equality -- equality refuses deletion too
                raise SurvivorUnavailable("survivor_unavailable: recovery storage inside deletion target")
            kanban_reclaim.verify_unchanged(workspace, reclaimed)
            shutil.rmtree(workspace)  # noqa: gate-dominance -- caller gates liveness; verify_unchanged above gates reclaim proof
            kanban_reclaim.record(conn, task_id, reclaimed)
            return True
        if remote_host is not None:
            import shlex
            from hermes_cli.kanban_worker_pool import _ssh_argv
            proc = subprocess.run(
                _ssh_argv(remote_host, 'python3 -c ' + shlex.quote(_REMOTE_PROOF) + ' ' + shlex.quote(str(path))),
                capture_output=True, text=True, encoding="utf-8", timeout=60, stdin=subprocess.DEVNULL,
                cwd=_ext.neutral_cwd(),
            )
            if proc.returncode != 0:
                raise SurvivorUnavailable('survivor_unavailable: remote workspace held: ' + (proc.stderr or '')[:200])
            return True
        if not path:
            raise SurvivorUnavailable("survivor_unavailable: deletion target missing")
        workspace = Path(path).expanduser().resolve(strict=True)
        if not workspace.is_dir():
            raise SurvivorUnavailable("survivor_unavailable: deletion target is not a directory")
        if (not board and worktree_root is None and conn is not None
                and next(workspace.iterdir(), None) is None and _no_repository_recorded(conn, task_id)):
            # An EMPTY tree that never recorded a repository (bases {}) holds
            # no bytes a survivor could vouch for, so no survivor claim is
            # needed to remove it. This is the Studio-side stub of a card that
            # ran on a pool host (its tree lives on that host): all 55
            # survivor-held removals of 11-30/12-01 were such stubs, bases {}
            # (t_e3b062bf). A recorded repository that vanished still goes
            # through the proof below. rmdir, not rmtree: it refuses with
            # ENOTEMPTY if an entry appeared since the read, and that falls
            # through to the full proof below.
            try:
                os.rmdir(workspace)
                return True
            except OSError as exc:
                if exc.errno != errno.ENOTEMPTY:
                    raise
        if board:
            if any(p.exists() and any(p.iterdir()) for p in
                   (workspace / "workspaces", workspace / "attachments")) or _repos(workspace):
                raise SurvivorUnavailable("survivor_unavailable: board has retained work; archive instead")
        elif conn is None:
            # Legacy direct worktree callers have no task connection. Never
            # capture to an invented task: allow only independently durable refs.
            repos = _repos(workspace)
            if not repos or any(
                (_git(repo, "status", "--porcelain", "--untracked-files=all").stdout
                 and not _residue_only(repo))
                or not _remote_survivor(repo, _git(repo, "rev-parse", "HEAD").stdout.decode().strip(),
                                        list(_published_refs(repo, workspace)))
                for repo in repos
            ):
                raise SurvivorUnavailable("survivor_unavailable: no task connection or durable ref")
        else:
            if _attachment_dir(conn, task_id).resolve().is_relative_to(workspace):  # noqa: root-equality -- equality refuses deletion too
                raise SurvivorUnavailable("survivor_unavailable: recovery storage inside deletion target")
            preserve(conn, task_id, cleanup=True, workspace=workspace)
            push_unpushed_survivor(conn, task_id, workspace)
            # Prism 1ad439690afa: the capture + push took time after the proof's status read. Re-read
            # every repository ONCE more, uncached, right before the bytes go, and compare it to what
            # the capture saw: a NEW or CHANGED entry is work that landed after the proof (the captured
            # dirt itself is covered by the patch just preserved, so equality is the test, not residue).
            before = {k: list(v) for k, v in _STATUS_CACHE.items()}
            before_fp = dict(_STAT_CACHE)
            _STATUS_CACHE.clear()
            _STAT_CACHE.clear()
            for repo in _repos(workspace):
                k = os.fspath(repo)
                seen = before.get(k)
                if seen is not None and (_status_records(repo) != seen or _STAT_CACHE.get(k) != before_fp.get(k)):
                    raise SurvivorUnavailable(
                        "survivor_unavailable: workspace changed after its proof "
                        f"({str(repo.relative_to(workspace)) or '.'})")
        if worktree_root is not None:
            # Preserve upstream's handle-release retry, still without --force.
            result = _git(worktree_root, "worktree", "remove", str(workspace), check=False)
            if result.returncode:
                import time
                time.sleep(0.1)
                result = _git(worktree_root, "worktree", "remove", str(workspace), check=False)
            if result.returncode:
                raise SurvivorUnavailable("survivor_unavailable: git refused workspace removal")
        else:
            shutil.rmtree(workspace)  # noqa: gate-dominance -- caller gates liveness; branches above refuse missing survivor proof
        return True
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        reason = str(exc) if isinstance(exc, SurvivorUnavailable) else "survivor_unavailable: removal failed"
        if conn is not None and task_id is not None:
            _hold(conn, task_id, reason)
        else:
            _log.warning("Workspace HELD: %s", reason)
        if board:
            raise SurvivorUnavailable(reason) from exc
        return False


def _store(conn, task_id, name, data, content_type):
    if len(data) > kb.KANBAN_ATTACHMENT_MAX_BYTES:
        raise SurvivorUnavailable("survivor_unavailable: implementation artifact exceeds attachment limit")
    path = _write_patch(_attachment_dir(conn, task_id) / name, data)
    if not any(a.stored_path == str(path) for a in kb.list_attachments(conn, task_id)):
        kb.add_attachment(conn, task_id, filename=path.name, stored_path=str(path),
                          content_type=content_type, size=len(data), uploaded_by="harness")
    return {"path": str(path), "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


# --------------------------------------------------------------------------- NOT PUSHED -> pushed
# t_947cea0e (2026-09-29): a 22 KB implementation.patch was recorded as a
# ``NOT PUSHED`` survivor attachment and the design was lost until the card was
# re-minted (t_af7d0f70). A patch attachment is a recovery artifact nobody
# looks at; a branch on the remote is what a reviewer or the next worker finds.
# So when a card that is NOT done records a NOT PUSHED survivor with bytes in
# it, every repository with unpublished work is pushed as a synthesized commit
# (working tree incl. untracked, parent HEAD; the worker's index and branch are
# untouched) to ``kanban-survivor/<task_id>`` on its push remote, and the ref is
# commented on the card (t_dadfedb2). Pushed by URL so no remote-tracking ref
# changes: the next capture still records the patch too. Best-effort: a failed
# push is commented as a failure and never blocks the capture or the removal.

SURVIVOR_BRANCH_PREFIX = "kanban-survivor/"
_PUSH_TIMEOUT = 120


def _unpushed_patch_survivor(conn, task_id):
    row = conn.execute(
        "SELECT survivor FROM task_workspace_survivors WHERE task_id = ?", (task_id,)
    ).fetchone()
    try:
        survivor = json.loads(row[0]) if row and row[0] else None
    except (TypeError, ValueError):
        return None
    if not isinstance(survivor, dict) or survivor.get("notice") != "NOT PUSHED":
        return None
    if survivor.get("kind") == "patch" and int(survivor.get("bytes") or 0) > 0:
        return survivor
    if survivor.get("kind") == "bundle" and survivor.get("bundles"):
        return survivor
    return None


def _push_target(repo):
    """``(remote name, push url)``: the branch's upstream remote, else origin, else the first."""
    names = []
    upstream = _git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", check=False)
    if upstream.returncode == 0 and b"/" in upstream.stdout:
        names.append(upstream.stdout.decode().strip().split("/", 1)[0])
    names.append("origin")
    names.extend(_git(repo, "remote", check=False).stdout.decode().split())
    for name in names:
        url = _git(repo, "remote", "get-url", "--push", name, check=False)
        if url.returncode == 0 and url.stdout.strip():
            return name, url.stdout.decode().strip()
    return None, None


def _url_git(repo, url, verb, *args, **kwargs):
    """``git <verb> <url> ...`` with the URL in the environment, never in argv: a push URL can embed a
    token, and argv is readable by every local user (Prism 4a6b4c68639b). The alias is fresh per call:
    git merges ``--config-env`` with any ``remote.<alias>.*`` already in the repo config, so a fixed
    name could pick up a configured ``pushurl``/``url`` and push elsewhere (Prism 5845609f8e2a)."""
    alias = f"kanban-survivor-push-{secrets.token_hex(8)}"
    env = dict(os.environ, KANBAN_PUSH_URL=url)
    auth = []
    parts = urlsplit(url)
    if parts.scheme in ("http", "https") and "@" in parts.netloc:
        # git hands the resolved URL to ``git-remote-http(s)`` as argv (Prism 5845609f8e2a r2): give git
        # the URL without userinfo and the credential through a helper that reads it from the env.
        # Both the helper and the reset of inherited helpers are scoped to the original scheme://host,
        # so a ``url.*.insteadOf`` that rewrites the stripped URL to another host never gets the
        # token (Prism 5dc9df23effa).
        user, _, password = parts.netloc.rpartition("@")[0].partition(":")
        host = parts.netloc.rpartition("@")[2]
        scope = f"credential.{parts.scheme}://{host}.helper"
        env.update(KANBAN_PUSH_URL=parts._replace(netloc=host).geturl(),
                   KANBAN_PUSH_USER=unquote(user), KANBAN_PUSH_PASS=unquote(password))
        auth = ["-c", f"{scope}=",
                "-c", f"{scope}=!f() {{ test \"$1\" = get || return 0; printf 'username=%s\\n"
                      "password=%s\\n' \"$KANBAN_PUSH_USER\" \"$KANBAN_PUSH_PASS\"; }; f"]
    return _git(repo, *auth, f"--config-env=remote.{alias}.url=KANBAN_PUSH_URL",
                verb, *args[:-1], alias, args[-1], env=env, **kwargs)


def _worktree_commit(repo, task_id):
    """A commit of the whole working tree (tracked + untracked, not ignored) on HEAD."""
    with tempfile.TemporaryDirectory(prefix="kanban-push-index-") as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / "index"))
        index = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-path", "index").stdout.decode().strip())
        if index.exists():
            shutil.copy2(index, env["GIT_INDEX_FILE"])
        else:
            _git(repo, "read-tree", "--empty", env=env)
        _git(repo, "add", "-A", "--", ".", env=env, lazy_fetch=True)
        tree = _git(repo, "write-tree", env=env).stdout.decode().strip()
    head = _git(repo, "rev-parse", "--verify", "HEAD", check=False)
    parents = ["-p", head.stdout.decode().strip()] if head.returncode == 0 else []
    identity = dict(os.environ, GIT_AUTHOR_NAME="Kanban survivor", GIT_COMMITTER_NAME="Kanban survivor",
                    GIT_AUTHOR_EMAIL="kanban@localhost", GIT_COMMITTER_EMAIL="kanban@localhost")
    return _git(repo, "commit-tree", tree, *parents, "-m",
                f"kanban survivor: {task_id} workspace (was NOT PUSHED)", env=identity).stdout.decode().strip()


def _oversize_branch(task_id, key):
    """``kanban-survivor/<task>`` for the workspace root, else ``.../<readable key>-<sha1(key)[:12]>``. The
    readable part alone collides (``a/b`` and ``a-b`` both sanitise to ``a-b``) and a second forced push
    would silently replace the first repo's snapshot (Prism P1 on hermes-agent#1636); the digest of the
    raw key keeps distinct keys on distinct refs."""
    if key == ".":
        return f"{SURVIVOR_BRANCH_PREFIX}{task_id}"
    readable = re.sub(r"[^A-Za-z0-9._-]+", "-", key).strip("-.") or "repo"
    digest = hashlib.sha1(key.encode("utf-8", "surrogateescape")).hexdigest()[:12]
    return f"{SURVIVOR_BRANCH_PREFIX}{task_id}/{readable}-{digest}"


def _push_oversize(repo, key, task_id, workspace):
    """``(ref, None)`` once the whole working tree of ``repo`` is a commit on a durable remote, read back
    by ``ls-remote``; else ``(None, why)``. The commit holds what ``_snapshot`` would have (tracked +
    untracked, not ignored) on HEAD, so the ref vouches for exactly the bytes the refused artifact held."""
    name, url = _push_target(repo)
    if not url:
        return None, "no push remote configured"
    if not _durable_remote(repo, name, workspace):
        return None, f"push remote {name} is not durable"
    branch = _oversize_branch(task_id, key)
    try:
        sha = _worktree_commit(repo, task_id)
        pushed = _url_git(repo, url, "push", "--force", "--no-verify", f"{sha}:refs/heads/{branch}",
                          check=False, timeout=_PUSH_TIMEOUT)
        if pushed.returncode:
            return None, f"git push rc={pushed.returncode}"
        seen = _url_git(repo, url, "ls-remote", f"refs/heads/{branch}", check=False, timeout=_PUSH_TIMEOUT)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return None, _ext.redact(str(exc))[:200]
    if seen.returncode or seen.stdout.decode().split()[:1] != [sha]:
        return None, "pushed ref did not read back"
    _log.warning("kanban survivor: %s repository %s over the attachment limit; pushed %s @ %s",
                 task_id, key, branch, sha)
    return {"remote": name, "url": _ext.redact(url), "branch": branch, "sha": sha,
            "matched_by": "oversize-push"}, None


def push_unpushed_survivor(conn, task_id, workspace):
    """Push a not-done card's NOT PUSHED survivor work and comment the ref. Never raises."""
    try:
        task = kb.get_task(conn, task_id)
        if task is None or task.status == "done" or _unpushed_patch_survivor(conn, task_id) is None:
            return []
        workspace = Path(workspace)
        branch = SURVIVOR_BRANCH_PREFIX + task_id
        results = []
        for repo in _repos(workspace):
            key = str(repo.relative_to(workspace)) if repo != workspace else "."
            try:
                head = _git(repo, "rev-parse", "--verify", "HEAD", check=False)
                dirty = _git(repo, "status", "--porcelain", "--untracked-files=all").stdout
                if not dirty and head.returncode == 0 and _remote_survivor(
                        repo, head.stdout.decode().strip(), list(_published_refs(repo, workspace))):
                    continue
                name, url = _push_target(repo)
                if not url:
                    results.append({"repository": key, "error": "no push remote configured"})
                    continue
                sha = _worktree_commit(repo, task_id)
                _url_git(repo, url, "push", "--force", "--no-verify", f"{sha}:refs/heads/{branch}",
                         timeout=_PUSH_TIMEOUT)
                results.append({"repository": key, "remote": name, "url": _ext.redact(url),
                                "branch": branch, "sha": sha})
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                results.append({"repository": key, "error": _ext.redact(str(exc))})
        if not results:
            return []
        pushed = [r for r in results if "sha" in r]
        failed = [r for r in results if "error" in r]
        lines = [f"survivor pushed ({task.status}, was NOT PUSHED): "
                 f"{r['url']} {r['branch']} @ {r['sha']} (repository {r['repository']})" for r in pushed]
        lines += [f"survivor push FAILED for repository {r['repository']}: {r['error']}; "
                  "only the patch attachment holds this work" for r in failed]
        kb.add_comment(conn, task_id, "kanban", "\n".join(lines))
        with kb.write_txn(conn):
            kb._append_event(conn, task_id, "workspace_survivor_pushed",
                             {"pushed": pushed, "failed": failed})
        return results
    except Exception:  # noqa: BLE001 - best-effort; the capture already landed
        _log.exception("kanban survivor: push of NOT PUSHED survivor failed for %s", task_id)
        return []


# --------------------------------------------------------------------------- landed by content (t_503fa4b0)
# A done card's tree is held whenever the per-repository capture above cannot express it: a nested repository,
# a shallow boundary, a dead worktree link, a capture over the attachment cap. On 12-21 that held 103 trees
# (68.3 GiB) whose work had landed, several by squash so ancestry never sees it. `content_verdict` asks the
# question the hold stands for instead: is anything in this tree NOT already on its remote's default branch,
# judged by content, and is everything else a class the code names as rebuildable? Read-only: every git write
# goes to a throwaway probe repository, never into the workspace.

CONTENT_REMAINDER_CAP = 50 * 1024 * 1024   # bytes outside every repo and every rebuildable class we attach
_CONTENT_MAX_REFS = 200                    # local refs judged per repository before it holds as "too many"
_CONTENT_FETCH_TIMEOUT = 600

# Rebuildable classes, by name. A directory component in one of these sets makes every file below it that
# class; a file name matching one of the patterns makes that file that class. Nothing else is rebuildable.
REBUILDABLE_DIRS = {
    "dependency folder": frozenset(_DERIVED_DIRS | {"site-packages", ".tox", ".nox", ".eggs"}),
    "cache": frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".cache", ".hypothesis"}),
}
REBUILDABLE_FILES = {
    "database snapshot": ("*.db", "*.db-wal", "*.db-shm", "*.db-journal",
                          "*.sqlite", "*.sqlite3", "*.sqlite-wal", "*.sqlite-shm"),
    "cache": _RESIDUE_FILES,
    "dry-run output": ("*dry-run*", "*dryrun*", "*dry_run*"),
}


def rebuildable_class(rel):
    """The rebuildable class of a workspace-relative FILE path, or None."""
    parts = [p for p in str(rel).split("/") if p]
    for name, dirs in REBUILDABLE_DIRS.items():
        if any(p in dirs for p in parts[:-1]):
            return name
    for name, patterns in REBUILDABLE_FILES.items():
        if parts and any(fnmatch.fnmatchcase(parts[-1], pat) for pat in patterns):
            return name
    return None


class _Unlanded(Exception):
    """One concrete thing in the tree that is not on the default branch by content."""


class ContentContext:
    """Per-sweep cache: one probe repository per remote URL, holding that remote's default branch.

    The probe borrows objects from the fleet mirror when one exists, so the fetch is incremental. Blob writes
    from building a checkout's tree land in the probe, never in the workspace. ``close()`` removes the probes.
    """

    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="kanban-content-")
        self._remotes = {}      # url -> dict(probe, tip, error)
        self._blobs = {}        # probe -> frozenset of blob ids reachable from the default branch
        self.judged = set()     # (url, commit) already judged landed (linked worktrees share refs)

    def close(self):
        self._tmp.cleanup()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def remote(self, url, workspace):
        if url not in self._remotes:
            self._remotes[url] = self._fetch(url, workspace)
        found = self._remotes[url]
        if found.get("error"):
            raise _Unlanded(found["error"])
        return found

    def _fetch(self, url, workspace):
        upstream = _local_upstream(url)
        if upstream is not None:
            # A clone of a local checkout (~/.hermes/hermes-agent): the durable default branch is that
            # checkout's own network origin, not whatever branch the checkout has out. The local path is never
            # the authority here, so its storage does not matter.
            if upstream not in self._remotes:
                self._remotes[upstream] = self._fetch(upstream, workspace)
            return dict(self._remotes[upstream], via=upstream)
        why = _content_remote_refused(url, workspace)
        if why:
            return {"error": why}
        probe = Path(self._tmp.name) / f"r{len(self._remotes)}.git"
        _git(Path(self._tmp.name), "init", "-q", "--bare", str(probe))
        _git(probe, "config", "core.bare", "false")
        mirror = _content_mirror(url)
        if mirror is not None:
            (probe / "objects" / "info" / "alternates").write_text(str(mirror / "objects") + "\n", encoding="utf-8")
        try:
            got = _git(probe, "fetch", "-q", "--no-tags", url, "+HEAD:refs/heads/default", check=False,
                       timeout=_CONTENT_FETCH_TIMEOUT, network=True)
        except subprocess.TimeoutExpired:
            return {"error": f"cannot read the default branch of {_ext.redact(url)} (fetch timed out)"}
        if got.returncode:
            return {"error": f"cannot read the default branch of {_ext.redact(url)} (fetch rc={got.returncode})"}
        tip = _git(probe, "rev-parse", "refs/heads/default^{commit}").stdout.decode().strip()
        # Every commit the remote advertises (heads and tags, peeled): a local ref already there is durable on
        # the remote and is not this card's work (an upstream tag, another card's pushed branch).
        try:
            listed = _git(probe, "ls-remote", url, check=False, timeout=120, network=True)
        except subprocess.TimeoutExpired:
            listed = None
        advertised = set()
        if listed is not None and listed.returncode == 0:
            advertised = {line.split(b"\t", 1)[0].decode() for line in listed.stdout.splitlines() if b"\t" in line}
        return {"probe": probe, "tip": tip, "tree": _git(probe, "rev-parse", tip + "^{tree}").stdout.decode().strip(),
                "advertised": advertised, "mirror": mirror}

    def advertised_present(self, url):
        """The advertised commits the probe or its mirror holds a ref to; computed once per remote.

        Intersected with local ref tips instead of asking ``cat-file`` per sha: each MISSING object makes git
        rescan every pack of every alternate, and a probe on the hermes-home mirror spent minutes on it.
        """
        found = self._remotes[url]
        if "present" not in found:
            local = set()
            for git_dir in (found["probe"], found.get("mirror")):
                if git_dir is None:
                    continue
                out = _git(found["probe"], "--git-dir", str(git_dir), "for-each-ref",
                           "--format=%(objectname) %(*objectname)", check=False, timeout=120).stdout.decode()
                local.update(out.split())
            found["present"] = sorted(found["advertised"] & local)
        return found["present"]

    def blobs(self, url):
        probe = self._remotes[url]["probe"]
        if probe not in self._blobs:
            out = _git(probe, "rev-list", "--objects", "--filter=object:type=blob", "refs/heads/default",
                       timeout=600).stdout
            self._blobs[probe] = frozenset(line.split(b" ", 1)[0].decode() for line in out.splitlines() if line)
        return self._blobs[probe]


def _content_remote_refused(url, workspace):
    """Why ``url`` cannot be the durable default branch, or ''. A local path inside a disposable root is not, nor
    one that borrows objects (alternates): deleting the workspace can take the objects its refs name."""
    if _is_network_url(url):
        return ""
    parsed = urlsplit(url)
    if parsed.scheme not in {"", "file"} or parsed.netloc not in {"", "localhost"}:
        return f"remote {_ext.redact(url)} is not a recognised transport"
    path = Path(unquote(parsed.path) if parsed.scheme else url).expanduser()
    try:
        path = path.resolve(strict=True)
    except OSError:
        return f"remote {_ext.redact(url)} does not exist"
    for root in _excluded_roots(workspace):
        try:
            if path.is_relative_to(Path(root).resolve()):
                return f"remote {_ext.redact(url)} is inside a disposable root"
        except OSError:
            continue
    if not _independent_storage(path, workspace):
        return f"remote {_ext.redact(url)} does not hold its own objects (alternates, symlinks or a partial clone)"
    return ""


_GITHUB_REPO = re.compile(r"github\.com[:/][^/]+/(?P<repo>[^/]+?)(?:\.git)?/?$")


def _is_network_url(url):
    parsed = urlsplit(url)
    return parsed.scheme in {"https", "http", "ssh", "git"} or (
        not parsed.scheme and ":" in url and not url.startswith(("/", ".")))


def _local_upstream(url):
    """The network origin of a local-path remote that is itself a clone, or None."""
    if _is_network_url(url):
        return None
    parsed = urlsplit(url)
    path = Path(unquote(parsed.path) if parsed.scheme else url).expanduser()
    if not path.is_dir():
        return None
    got = _git(path, "config", "--get", "remote.origin.url", check=False)
    origin = got.stdout.decode().strip() if got.returncode == 0 else ""
    return origin if _is_network_url(origin) else None


def _content_mirror(url):
    """A fleet mirror to borrow objects from: the repo's own, else a fork's (same repo name, another owner). The
    upstream NousResearch/hermes-agent shares nearly all history with the ANG-Ventures mirror; without it a
    probe fetch pulled 1.5 GB and timed out."""
    try:
        from hermes_cli import kanban_clone
        parsed = kanban_clone.parse_fleet_repo(url)
        if parsed is not None:
            mirror = kanban_clone.mirror_path(*parsed)
            if (mirror / "objects").is_dir():
                return mirror
        m = _GITHUB_REPO.search(url)
        if m is None:
            return None
        return next((p for p in sorted(kanban_clone.mirrors_root().glob(f"*/{m['repo']}.git"))
                     if (p / "objects").is_dir()), None)
    except Exception:  # noqa: BLE001 - a mirror only makes the fetch cheaper
        return None


def _checkout_kind(path):
    """('repo'|'linked'|'dangling'|'bare', git_dir, common_dir) for a directory that is a checkout, else None."""
    dot = path / ".git"
    if dot.is_dir() and not dot.is_symlink():
        common = dot
        commondir = dot / "commondir"
        if commondir.is_file():
            common = (dot / commondir.read_text(encoding="utf-8-sig").strip()).resolve()
        return "repo", dot, common
    if dot.is_file() and not dot.is_symlink():
        text = dot.read_text(errors="replace", encoding="utf-8-sig").strip()
        target = text[len("gitdir:"):].strip() if text.startswith("gitdir:") else ""
        target = (path / target).resolve() if target else None
        if target is not None and (target / "HEAD").is_file():
            common = target
            if (target / "commondir").is_file():
                common = (target / (target / "commondir").read_text(encoding="utf-8-sig").strip()).resolve()
            return "linked", target, common
        common = target.parent.parent if target is not None and target.parent.name == "worktrees" else None
        return "dangling", None, common if common is not None and (common / "config").is_file() else None
    if (path / "HEAD").is_file() and (path / "objects").is_dir() and (path / "refs").is_dir():
        return "bare", path, path
    return None


def _origin_url(common):
    if common is None:
        return None
    cfg = ["config", "--file", str(common / "config")]
    url = _git(common, *cfg, "--get", "remote.origin.url", check=False)
    if url.returncode == 0 and url.stdout.strip():
        return url.stdout.decode().strip()
    urls = _git(common, *cfg, "--get-regexp", r"^remote\..*\.url$", check=False).stdout.decode().split("\n")
    urls = [u.split(" ", 1)[1] for u in urls if " " in u]
    return urls[0] if len(urls) == 1 else None


def _probe_env(remote, common, *, index=None, work_tree=None):
    env = {"GIT_DIR": str(remote["probe"]), "GIT_OPTIONAL_LOCKS": "0"}
    if common is not None and (common / "objects").is_dir():
        env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(common / "objects")
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    if work_tree is not None:
        env["GIT_WORK_TREE"] = str(work_tree)
    return dict(os.environ, **env)


def _tree_entries(probe, tree, env):
    out = _git(probe, "ls-tree", "-rz", "--full-tree", tree, env=env).stdout
    entries = {}
    for item in out.split(b"\0"):
        if item:
            meta, path = item.split(b"\t", 1)
            mode, _kind, sha = meta.split()
            entries[path.decode("utf-8", "surrogateescape")] = (mode.decode(), sha.decode())
    return entries


_CONTENT_VERSIONS = 200   # versions of one path on the default branch a change is merged against


def _judge_tree(ctx, url, remote, tree, base, env, label, *, deletions=True):
    """Raise _Unlanded naming the first path ``tree`` changes (against merge-base commit ``base``, or against the
    tip when ``base`` is None) that the default branch does not hold.

    A changed file is landed when its bytes are the tip's, or appear anywhere in the default branch's history
    (a squash merge), or when merging the change (base -> tree) onto some version of the file the default
    branch held since ``base`` gives exactly that version: the change was in it (a squash or rebase onto a newer
    main, then edited later on main).
    """
    probe = remote["probe"]
    tip = _tree_entries(probe, remote["tree"], env)
    mine = _tree_entries(probe, tree, env)
    if base is not None:
        old = _tree_entries(probe, base + "^{tree}", env)
        changed = {p for p in set(old) | set(mine) if old.get(p) != mine.get(p)}
    else:
        old = {}
        # No merge base (a dead worktree link's plain copy): judge every file it holds against the branch.
        # A path it lacks carries no bytes.
        changed = {p for p in mine if mine[p] != tip.get(p)}
    for path in sorted(changed):
        new = mine.get(path)
        if new is None:
            # A deletion relative to the base: landed only when the default branch no longer has the path.
            if deletions and old.get(path) is not None and tip.get(path) is not None:
                raise _Unlanded(f"{label}{path} deleted, still on the default branch")
            continue
        mode, sha = new
        if new == tip.get(path):
            continue
        if mode != "160000" and mode != (old.get(path) or ("100644",))[0] and mode != (tip.get(path) or (None,))[0]:
            # A mode change (chmod +x, file <-> symlink) is landed only when the tip has that mode at the path:
            # the byte checks below look at the blob alone.
            raise _Unlanded(f"{label}{path} mode {mode} is not on the default branch")
        if mode == "160000":
            # A submodule pin: the child checkout is judged on its own, the pin itself here.
            if _gitlink_on_default(probe, env, path, sha):
                continue
            raise _Unlanded(f"{label}{path} submodule pin {sha[:12]} is not on the default branch")
        if sha in ctx.blobs(url):
            continue   # bytes in default history
        before = old.get(path)
        if before is not None and _merged_into_some_version(probe, env, remote, base, path, before[1], sha):
            continue
        raise _Unlanded(f"{label}{path} is not on the default branch by content")


def _gitlink_on_default(probe, env, path, sha):
    """True when the default branch ever pinned submodule ``path`` at ``sha``."""
    log = _git(probe, "log", "--no-renames", "--format=", "--raw", "-z", "--no-abbrev", "refs/heads/default", "--",
               path, env=env, check=False, timeout=120)
    items = log.stdout.decode("utf-8", "surrogateescape").split("\0")
    # Records are ":<modes> <shas> <status>\0<path>\0"; the pathspec also matches paths below ``path``.
    return any(meta.strip().startswith(":") and meta.split()[3:4] == [sha] and got == path
               for meta, got in zip(items, items[1:]))


def _merged_into_some_version(probe, env, remote, base, path, before, mine):
    versions = []
    tip_blob = _git(probe, "rev-parse", "--verify", "-q", f"{remote['tip']}:{path}", env=env, check=False)
    if tip_blob.returncode == 0:
        versions.append(tip_blob.stdout.decode().strip())
    log = _git(probe, "log", "--no-renames", "--format=", "--raw", "--no-abbrev", f"-n{_CONTENT_VERSIONS}",
               f"{base}..{remote['tip']}", "--", path, env=env, check=False, timeout=120)
    for line in log.stdout.decode("utf-8", "surrogateescape").splitlines():
        fields = line.split("\t", 1)[0].split()
        if len(fields) >= 4 and fields[3].strip("0") and fields[3] not in versions:
            versions.append(fields[3])
    blob = lambda sha: _git(probe, "cat-file", "blob", sha, env=env).stdout  # noqa: E731
    with tempfile.TemporaryDirectory(prefix="kanban-content-merge-") as tmp:
        # Plain files, not `merge-file --object-id`: git 2.53 aborts that under GIT_DIR + alternates
        # ("BUG: repository.c: cannot reinitialize an already-initialized object directory").
        ours, theirs_base = Path(tmp) / "ours", Path(tmp) / "base"
        ours.write_bytes(blob(mine))
        theirs_base.write_bytes(blob(before))
        for version in versions:
            theirs = Path(tmp) / "theirs"
            want = blob(version)
            theirs.write_bytes(want)
            merged = subprocess.run(["git", "merge-file", "-p", str(ours), str(theirs_base), str(theirs)],
                                    capture_output=True, timeout=60, cwd=tmp, stdin=subprocess.DEVNULL,
                                    env=_git_env())
            if merged.returncode == 0 and merged.stdout == want:
                return True
    return False


def _judge_checkout(ctx, workspace, ck, kind, git_dir, common, nested, scratch):
    """Judge one checkout. Raises _Unlanded; returns (summary dict, ignored workspace-relative paths)."""
    rel = str(ck.relative_to(workspace)) if ck != workspace else "."
    label = "" if rel == "." else rel + "/"
    url = _origin_url(common)
    if url is None:
        why = "has no remote" if kind != "dangling" else "is a dead worktree link with no readable remote"
        raise _Unlanded(f"{rel} {why}")
    remote = ctx.remote(url, workspace)
    probe = remote["probe"]
    env = _probe_env(remote, common)
    summary = {"checkout": rel, "kind": kind, "remote": _ext.redact(url), "tip": remote["tip"]}
    if common is not None and kind != "dangling":
        # Heads, tags (an annotated tag peeled to its commit) and remote-tracking refs: a tracking ref whose
        # branch was deleted on the remote can be the last name for a commit.
        refs = _git(probe, "--git-dir", str(common), "for-each-ref", "--format=%(objectname) %(*objectname)",
                    "refs/heads", "refs/tags", "refs/remotes", env=env).stdout.decode().split()
        # Every stash entry is judged like a ref: its work-tree commit, its index commit, its untracked commit.
        stash = _git(probe, "--git-dir", str(common), "log", "-g", "--format=%H %P", "refs/stash", check=False)
        if stash.returncode == 0:
            for line in stash.stdout.decode().splitlines():
                shas = line.split()
                refs += shas[:1] + shas[2:]
        # HEAD too, bare included: a detached HEAD can be the only name for a commit.
        head = _git(probe, "--git-dir", str(git_dir), "rev-parse", "--verify", "-q", "HEAD^{commit}", check=False)
        if head.returncode == 0:
            refs.append(head.stdout.decode().strip())
        refs = sorted(set(refs) - remote["advertised"])
        kinds = {}
        if refs:
            out = _git(probe, "cat-file", "--batch-check=%(objectname) %(objecttype)", env=env, check=False,
                       input="".join(f"{sha}\n" for sha in refs).encode(), timeout=300).stdout.decode()
            kinds = dict(line.split(" ", 1) for line in out.splitlines() if line.count(" ") == 1)
        for sha in refs:
            if kinds.get(sha) in {"tree", "blob"}:
                raise _Unlanded(f"{rel} has a local ref to a {kinds[sha]} {sha[:12]} the remote does not advertise")
            if kinds.get(sha) not in {"commit", "tag"}:
                raise _Unlanded(f"{rel} has a ref to {sha[:12]} git cannot read")
        # An annotated tag object is dropped: its peeled commit is in the list too. A commit is kept only when the
        # tip or an advertised commit does not reach it; one rev-list for all of them (one per ref took minutes on a
        # clone with hundreds of tracking refs).
        refs = [sha for sha in refs if kinds[sha] == "commit"]
        if refs:
            negated = [remote["tip"]] + (ctx.advertised_present(url) if remote["advertised"] else [])
            out = _git(probe, "rev-list", "--stdin", env=env, check=False, timeout=600,
                       input="".join([f"{sha}\n" for sha in refs] + [f"^{a}\n" for a in negated]).encode())
            if out.returncode:
                raise _Unlanded(f"{rel} history cannot be walked (rev-list rc={out.returncode})")
            # Every unreached commit, not only the tips: a branch that adds a file and reverts it holds the only
            # copy in the middle commit.
            refs = out.stdout.decode().split()
        if len(refs) > _CONTENT_MAX_REFS:
            raise _Unlanded(f"{rel} has {len(refs)} local commits no remote ref reaches (over {_CONTENT_MAX_REFS})")
        for sha in refs:
            if (url, sha) in ctx.judged:
                continue
            base = _git(probe, "merge-base", sha, remote["tip"], env=env, check=False)
            base = base.stdout.decode().strip() if base.returncode == 0 else None
            _judge_tree(ctx, url, remote, sha + "^{tree}", base, env, f"{label}commit {sha[:12]}: ")
            ctx.judged.add((url, sha))
    if kind == "bare":
        return summary, []
    # The work tree as git would commit it (tracked + untracked, minus ignored), written into the probe.
    # The checkout's own info/exclude: the probe is GIT_DIR, so git would read the probe's instead.
    exclude = common / "info" / "exclude" if common is not None else None
    (probe / "info").mkdir(exist_ok=True)
    (probe / "info" / "exclude").write_bytes(exclude.read_bytes() if exclude is not None and exclude.is_file() else b"")
    index = scratch / f"index-{len(list(scratch.iterdir()))}"
    base = head = None
    if kind != "dangling":
        got = _git(probe, "--git-dir", str(git_dir), "rev-parse", "--verify", "-q", "HEAD^{commit}", check=False)
        if got.returncode == 0:
            head = got.stdout.decode().strip()
            mb = _git(probe, "merge-base", head, remote["tip"], env=env, check=False)
            base = mb.stdout.decode().strip() if mb.returncode == 0 else None
    wenv = _probe_env(remote, common, index=index, work_tree=ck)
    if git_dir is not None and (git_dir / "index").is_file():
        shutil.copyfile(git_dir / "index", index)
        # assume-unchanged (lowercase tag) and skip-worktree (S) make git trust the index over the file on disk,
        # so an edit under either flag is seen by neither tree check below.
        flagged = _git(probe, "ls-files", "-v", "-z", env=wenv, check=False, timeout=300)
        if flagged.returncode:
            raise _Unlanded(f"{rel} index flags cannot be read (ls-files rc={flagged.returncode})")
        for item in flagged.stdout.split(b"\0"):
            if item[:1].islower() or item[:2] == b"S ":
                raise _Unlanded(f"{label}{item[2:].decode('utf-8', 'surrogateescape')} has an index flag "
                                "(assume-unchanged or skip-worktree): its work-tree bytes are not read")
        # The index as it stands: a staged version can differ from both HEAD and the work tree.
        staged = _git(probe, "write-tree", env=wenv, check=False)
        if staged.returncode:
            raise _Unlanded(f"{rel} index cannot be written as a tree (unmerged or unreadable entries)")
        staged = staged.stdout.decode().strip()
        if head is None or staged != _git(probe, "rev-parse", head + "^{tree}", env=env).stdout.decode().strip():
            # Staged bytes only: an entry missing from the index (an emptied mutation sandbox) is still on
            # disk and judged with the work tree below.
            _judge_tree(ctx, url, remote, staged, base, env, f"{label}staged: ", deletions=False)
    excl = [f":(exclude){p.relative_to(ck)}" for p in nested]
    added = _git(probe, "add", "-A", "--", ".", *excl, env=wenv, check=False, timeout=600)
    if added.returncode:
        index.unlink(missing_ok=True)
        added = _git(probe, "add", "-A", "--", ".", *excl, env=wenv, check=False, timeout=600)
        if added.returncode:
            raise _Unlanded(f"{rel} work tree cannot be read by git (add rc={added.returncode})")
    # A nested checkout is excluded above, so its gitlink keeps the index's pin: a child moved to another commit
    # without staging it in the parent is a pin change only the work tree records.
    pins = _git(probe, "ls-files", "-s", "-z", "--", *[str(p.relative_to(ck)) for p in nested], env=wenv,
                check=False, timeout=300) if nested else None
    if pins is not None:
        if pins.returncode:
            raise _Unlanded(f"{rel} submodule pins cannot be read (ls-files rc={pins.returncode})")
        for item in pins.stdout.split(b"\0"):
            meta, _, sub = item.partition(b"\t")
            fields = meta.split()
            if len(fields) != 3 or fields[0] != b"160000":
                continue
            child = ck / sub.decode("utf-8", "surrogateescape")
            got = _git(child, "rev-parse", "--verify", "-q", "HEAD^{commit}", check=False)
            if got.returncode or got.stdout.strip() != fields[1]:
                raise _Unlanded(f"{label}{sub.decode('utf-8', 'surrogateescape')} checkout is not at the pinned "
                                f"{fields[1].decode()[:12]} (an unstaged submodule pin change)")
    tree = _git(probe, "write-tree", env=wenv).stdout.decode().strip()
    _judge_tree(ctx, url, remote, tree, base, env, label)
    ignored = _git(probe, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory",
                   "--", ".", *excl, env=wenv).stdout
    paths = [label + p.decode("utf-8", "surrogateescape") for p in ignored.split(b"\0") if p]
    index.unlink(missing_ok=True)
    summary["base"] = base
    return summary, paths


def tree_fingerprint(workspace):
    """Every entry under ``workspace`` (path, type, size, mtime, ctime): the deleter re-reads it before removing."""
    return _tree_scan(workspace)[0]


def _tree_scan(workspace):
    """(fingerprint, total lstat bytes) of every entry under ``workspace``, .git internals included."""
    workspace = Path(workspace)
    h = hashlib.sha256()
    total = 0
    for here, dirs, files in os.walk(workspace, onerror=_raise_walk):
        dirs.sort()
        for name in sorted(dirs + files):
            p = Path(here) / name
            st = os.lstat(p)
            total += st.st_size
            rel = p.relative_to(workspace)
            # A git object file is named by its content, so path and size are its identity. Its mtime is not:
            # git "freshens" an object it finds in an alternate store (utime) when the probe writes the same
            # blob, and the content check borrows the workspace's object stores as alternates.
            # ctime too: a same-length rewrite that puts the old mtime back still moves it.
            times = "" if _in_object_store(rel.parts) else f"{st.st_mtime_ns}\0{st.st_ctime_ns}"
            h.update(f"{rel}\0{st.st_mode}\0{st.st_size}\0{times}\n".encode("utf-8", "surrogateescape"))
    return h.hexdigest(), total


def _raise_walk(exc):
    raise exc


def _in_object_store(parts):
    """True for a FILE below ``<.git or *.git>/objects/`` (a loose object, a pack, its index)."""
    for i, part in enumerate(parts[1:-1], start=1):
        if part == "objects" and (parts[i - 1] == ".git" or parts[i - 1].endswith(".git")
                                  or ".git" in parts[:i - 1]):
            return True
    return False


# What git keeps at the top of a bare repository. Anything else there (a results file someone left beside HEAD)
# is not git's and is judged like any file outside a repository.
_BARE_GIT_FILES = frozenset({
    "HEAD", "config", "description", "packed-refs", "FETCH_HEAD", "ORIG_HEAD", "MERGE_HEAD", "index", "shallow",
    "COMMIT_EDITMSG", "gc.log", "gc.pid", "config.worktree",
})
_BARE_GIT_DIRS = frozenset({"objects", "refs", "info", "hooks", "logs", "worktrees", "branches", "modules",
                            "rr-cache", "lfs"})


def content_verdict(workspace, ctx):
    """Is ``workspace`` removable by content? Never adds or changes a file in it (git may refresh the mtime of
    an object it finds in the workspace's object store; :func:`tree_fingerprint` does not count those mtimes).

    Removable when every git checkout in it (repository, linked worktree, dead worktree link, bare repo) holds
    nothing missing from its remote's default branch by content, and every byte outside them is a rebuildable
    class or part of a remainder under ``CONTENT_REMAINDER_CAP`` that the caller attaches before removal. Returns a
    dict:
    removable, reason (names the path when held), checkouts, rebuildable {class: bytes}, remainder [paths],
    remainder_bytes, total_bytes, fingerprint.
    """
    cap = CONTENT_REMAINDER_CAP
    workspace = Path(workspace).resolve(strict=True)
    fingerprint, total = _tree_scan(workspace)
    checkouts, loose = {}, []
    for here, dirs, files in os.walk(workspace, onerror=_raise_walk):
        here_p = Path(here)
        found = _checkout_kind(here_p)
        if found is not None:
            checkouts[here_p] = found
        if ".git" in dirs:
            dirs.remove(".git")
        if found is not None and found[0] == "bare":
            dirs[:] = [d for d in dirs if d not in _BARE_GIT_DIRS]
            files = [f for f in files if f not in _BARE_GIT_FILES]
        for name in files + [d for d in dirs if (here_p / d).is_symlink()]:
            p = here_p / name
            if name == ".git" and found is not None:
                continue
            loose.append((p, os.lstat(p).st_size))
        dirs[:] = [d for d in dirs if not (here_p / d).is_symlink()]
    out = {"removable": False, "reason": "", "checkouts": [], "rebuildable": {}, "remainder": [],
           "remainder_bytes": 0, "total_bytes": total, "fingerprint": fingerprint}
    # A deinitialized submodule keeps its repository (and its refs) under <git dir>/modules with no checkout to
    # find. One no checkout here uses holds the tree.
    used = {c[2].resolve() for c in checkouts.values() if c[2] is not None}
    for c in checkouts.values():
        for store in (c[1], c[2]):
            modules = store / "modules" if store is not None else None
            if modules is None or not modules.is_dir() or not modules.resolve().is_relative_to(workspace):
                continue
            for here, dirs, files in os.walk(modules, onerror=_raise_walk):
                if "HEAD" in files and "objects" in dirs and Path(here).resolve() not in used:
                    out["reason"] = (f"{Path(here).relative_to(workspace)} is a submodule repository with no "
                                     "checkout (deinitialized); its refs are not judged")
                    return out
                dirs[:] = [d for d in dirs if d not in _BARE_GIT_DIRS - {"modules"}]
    roots = sorted(checkouts, key=lambda p: len(p.parts))
    ignored = {}    # checkout -> (ignored dirs, ignored files) as git reports them for that checkout
    with tempfile.TemporaryDirectory(prefix="kanban-content-index-") as scratch:
        try:
            for ck in roots:
                kind, git_dir, common = checkouts[ck]
                nested = [o for o in roots if o != ck and o.is_relative_to(ck)]
                summary, paths = _judge_checkout(ctx, workspace, ck, kind, git_dir, common, nested, Path(scratch))
                out["checkouts"].append(summary)
                ignored[ck] = ([workspace / p.rstrip("/") for p in paths if p.endswith("/")],
                               {workspace / p for p in paths if not p.endswith("/")})
        except _Unlanded as exc:
            out["reason"] = str(exc)
            return out
        except (SurvivorUnavailable, OSError, subprocess.SubprocessError, ValueError) as exc:
            out["reason"] = f"content check failed: {_ext.redact(str(exc))}"
            return out

    remainder = []
    for p, size in loose:
        own = max((c for c in roots if p.is_relative_to(c)), key=lambda c: len(c.parts), default=None)
        if own is not None and checkouts[own][0] == "bare":
            own = None   # a file git does not keep, beside a bare repository's own entries (filtered in the walk)
        if own is not None:
            dirs, files = ignored.get(own, ([], set()))
            if p not in files and not any(p.is_relative_to(d) for d in dirs):
                continue    # tracked or committable: judged by content above
        rel = str(p.relative_to(workspace))
        cls = rebuildable_class(rel)
        if cls is not None:
            out["rebuildable"][cls] = out["rebuildable"].get(cls, 0) + size
        else:
            remainder.append((rel, size))
    out["remainder"] = sorted(r for r, _ in remainder)
    out["remainder_bytes"] = sum(s for _, s in remainder)
    if out["remainder_bytes"] > cap:
        largest = sorted(remainder, key=lambda r: -r[1])[:3]
        out["reason"] = (f"{out['remainder_bytes']} bytes outside every repository and rebuildable class, over the "
                         f"{cap} cap (largest: " + ", ".join(f"{r} {s}" for r, s in largest) + ")")
        return out
    out["removable"] = True
    return out
