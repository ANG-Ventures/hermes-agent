"""``hermes kanban clone`` -- reference clones against shared fleet mirrors.

Provenance (card t_dad1edd7, split from t_b99d8978): kanban workers clone the
fleet repos by hand into their scratch workspaces. On 2026-09-23 there were 159
such clones on the Studio, 39 of hermes-home alone, each carrying a full object
store. The dispatcher creates an EMPTY scratch dir and never clones, so there
is no dispatcher call site to dedupe -- the clone has to go through a helper
the worker calls instead of ``git clone``.

The helper clones with ``git clone --reference-if-able <mirror> <url>``: the
new checkout borrows objects from a shared bare mirror via
``.git/objects/info/alternates`` and only downloads what the mirror lacks. The
git-clone options workers actually use (-q, --depth, --filter, --no-checkout,
--single-branch, --no-tags, --origin, -b, ...) are forwarded unchanged. The CLI
verb fetches one branch of a fleet repo unless told otherwise (one_branch_opts).

Mirrors live at ``<hermes fleet root>/mirrors/<owner>/<repo>.git`` (one per
GitHub owner so the Kyzcreig and ANG-Ventures forks never share a remote). The
root is the FLEET root even when HERMES_HOME is a profile dir: a per-profile
mirror would defeat the dedupe. Mirrors are created lazily on first use and
refreshed by a fetch-only cron (hermes-home scripts/mirrors-refresh.sh).

INVARIANT -- a mirror is NEVER pruned. Every dependent clone reads objects
out of the mirror through its alternates file; an object the mirror drops is
an object every dependent clone silently loses (``fatal: bad object``).
Mirrors are therefore created with:

  * ``extensions.preciousObjects=true`` (``core.repositoryformatversion=1``):
    git itself refuses to delete objects -- ``git gc --prune=now``, ``git
    prune`` and ``git repack -d`` fail instead of corrupting dependents. This
    is the load-bearing guard; it covers a human or agent at a terminal.
  * ``gc.auto=0`` / ``gc.pruneExpire=never`` / never-expire reflogs /
    ``fetch.prune=false``: defence in depth for git builds or tools that do
    not honour the extension.

hermes-home's ``scripts/mirrors-never-prune-lint.py`` checks both the mirror
configs and every tracked script for that.

LOCAL SOURCES (card t_e122e9cd): ``git clone <local path>`` takes git's local
shortcut and HARD-LINKS the source's packs into the clone. On 2026-09-25 one
~/.hermes pack had 135 links; every git "freshen" (utime) of it emitted ~135
FSEvents, and fseventsd/mds paid for each. A local-path source is therefore
cloned with ``--no-local`` (real pack transport, no links), borrowing from the
fleet mirror when the source's ``remote.origin.url`` is a fleet repo.
"""
from __future__ import annotations

import argparse
import contextlib
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable, Iterator, Optional, Sequence, Tuple

# GitHub owners whose repos get a shared mirror. Matched case-insensitively
# (GitHub owners are); the canonical spelling here names the mirror directory.
# ANG-Repositories is the fleet's public-mirror org (t_19293188: the helper
# cloned ANG-Repositories/hermes-agent with no mirror, 169 MB of own objects).
FLEET_OWNERS = ("ANG-Ventures", "Kyzcreig", "ANG-Repositories")

MIRRORS_ENV = "HERMES_KANBAN_MIRRORS_ROOT"

# Config written into every mirror BEFORE it holds a single object. Order
# matters: extensions.* is only honoured once repositoryformatversion is 1.
MIRROR_CONFIG = (
    ("core.repositoryformatversion", "1"),
    ("extensions.preciousObjects", "true"),
    ("gc.auto", "0"),
    ("maintenance.auto", "false"),
    ("gc.pruneExpire", "never"),
    ("gc.reflogExpire", "never"),
    ("gc.reflogExpireUnreachable", "never"),
    ("fetch.prune", "false"),
    ("remote.origin.fetch", "+refs/heads/*:refs/heads/*"),
)

# Inherited git env that would re-root or redirect a clone/fetch (the
# core.bare producer class, hermes-home tests/git_env_scrub_lint.py).
_SCRUB_ENV = (
    "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
)

_GITHUB_URL = re.compile(
    r"^(?:https?://(?:[^@/]+@)?github\.com/"
    r"|ssh://git@github\.com/"
    r"|git@github\.com:)"
    r"(?P<owner>[A-Za-z0-9][A-Za-z0-9-]*)/(?P<repo>[A-Za-z0-9._-]+?)"
    r"(?:\.git)?/?$"
)
_HTTP_USERINFO = re.compile(r"^(https?://)[^@/]+@")

# git-clone options forwarded verbatim: (flags, takes_value). Measured on the
# 365 real clone calls the hook denies (QA r1): -q on 108, --filter 57,
# --depth 28, --no-checkout 25, --origin 6, plus --single-branch / --no-tags.
_FORWARDED_OPTIONS = (
    (("-q", "--quiet"), False),
    (("-v", "--verbose"), False),
    (("-n", "--no-checkout"), False),
    (("--single-branch",), False),
    (("--no-single-branch",), False),
    (("--no-tags",), False),
    (("--recurse-submodules",), False),
    (("--shallow-submodules",), False),
    (("--sparse",), False),
    (("-b", "--branch"), True),
    (("-o", "--origin"), True),
    (("--depth",), True),
    (("--filter",), True),
    (("--shallow-since",), True),
    (("--shallow-exclude",), True),
)


class _Forward(argparse.Action):
    """Append the option (and its value) to ``git_opts`` in command-line order."""

    def __call__(self, parser, namespace, values, option_string=None):
        opts = list(getattr(namespace, self.dest, None) or [])
        long_flag = self.option_strings[-1]
        opts.append(long_flag if self.nargs == 0 else f"{long_flag}={values}")
        setattr(namespace, self.dest, opts)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Wire ``hermes kanban clone``'s arguments onto *parser*."""
    parser.add_argument("url", help="Repository URL")
    parser.add_argument("dest", nargs="?", default=None,
                        help="Destination directory (default: repo name)")
    for flags, takes_value in _FORWARDED_OPTIONS:
        parser.add_argument(
            *flags, dest="git_opts", action=_Forward,
            nargs=None if takes_value else 0,
            help=f"forwarded to git clone as {flags[-1]}",
        )
    parser.set_defaults(git_opts=[])


def parse_fleet_repo(url: str) -> Optional[Tuple[str, str]]:
    """Return ``(owner, repo)`` for a fleet GitHub URL, else ``None``."""
    m = _GITHUB_URL.match((url or "").strip())
    if not m:
        return None
    owner = m.group("owner")
    for canonical in FLEET_OWNERS:
        if owner.lower() == canonical.lower():
            return canonical, m.group("repo")
    return None


def strip_userinfo(url: str) -> str:
    """Drop ``user[:token]@`` from an https URL: the mirror config is shared."""
    return _HTTP_USERINFO.sub(r"\1", url)


def mirrors_root() -> Path:
    override = os.environ.get(MIRRORS_ENV, "").strip()
    if override:
        return Path(override)
    from hermes_constants import get_default_hermes_root

    # The fleet root, not the profile home: workers run with
    # HERMES_HOME=<root>/profiles/<name>, and a per-profile mirror would
    # defeat the dedupe.
    return get_default_hermes_root() / "mirrors"


def mirror_path(owner: str, repo: str) -> Path:
    return mirrors_root() / owner / (repo + ".git")


def default_dest(url: str) -> str:
    tail = (url or "").rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return tail[:-4] if tail.endswith(".git") else tail


def _git_env() -> dict:
    env = dict(os.environ)
    for key in _SCRUB_ENV:
        env.pop(key, None)
    return env


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], text=True, encoding="utf-8", errors="replace", capture_output=True, check=False, env=_git_env()
    )


def _must(res: subprocess.CompletedProcess, what: str) -> None:
    if res.returncode != 0:
        raise RuntimeError(f"{what} failed: {res.stderr.strip()}")


@contextlib.contextmanager
def _mirror_lock(mirror: Path) -> Iterator[None]:
    """Serialise lazy creation of one mirror across concurrent workers."""
    import fcntl

    lock_path = mirror.parent / (mirror.name + ".lock")
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def configure_mirror(mirror: Path, origin_url: str) -> None:
    for key, value in MIRROR_CONFIG:
        _must(_git("--git-dir", str(mirror), "config", key, value),
              f"setting {key} on mirror {mirror}")
    _must(_git("--git-dir", str(mirror), "config", "remote.origin.url", origin_url),
          f"setting remote.origin.url on mirror {mirror}")


def _set_head(mirror: Path, url: str) -> None:
    """Point the mirror's HEAD at the remote default branch (best effort)."""
    res = _git("ls-remote", "--symref", url, "HEAD")
    m = re.search(r"^ref:\s+(refs/heads/\S+)\s+HEAD$", res.stdout, re.MULTILINE)
    if res.returncode == 0 and m:
        _git("--git-dir", str(mirror), "symbolic-ref", "HEAD", m.group(1))


# Leftovers a killed git process can leave in a repo it was writing. A build
# that shows any of them is never promoted into a mirror.
_RESIDUE = re.compile(r"(^tmp_|\.lock$)")


def _build_prefix(repo: str) -> str:
    return f".{repo}.git.build-"


def _discard_dead_builds(parent: Path, repo: str) -> None:
    """Delete every staging repo of *repo* under *parent*.

    Called ONLY while holding the mirror flock. A builder holds that flock for
    its whole build, and the kernel drops it when the builder dies, so any
    staging repo that exists while we hold it belongs to a dead build: a
    SIGTERM/SIGKILL'd fetch leaves tmp_pack_*, ref and config locks behind,
    and git never resumes them. Deleting them is the only correct recovery.

    Reviewed exception to kanban's one-deletion-choke-point rule
    (tests/hermes_cli/test_kanban_survivor.py): this never touches a
    workspace, only ``<mirrors>/<owner>/.<repo>.git.build-*`` (and the r2
    ``.<repo>.git.partial`` name) -- direct, non-symlink children of the
    owner dir, checked after realpath.
    """
    import shutil

    root = os.path.realpath(parent)
    prefix = _build_prefix(repo)
    legacy = f".{repo}.git.partial"
    for child in parent.iterdir():
        if not (child.name.startswith(prefix) or child.name == legacy):
            continue
        if child.is_symlink() or not child.is_dir():
            continue
        if os.path.dirname(os.path.realpath(child)) != root:
            continue
        shutil.rmtree(child)


def _residue(repo_dir: Path) -> list:
    return sorted(
        str(p.relative_to(repo_dir))
        for p in repo_dir.rglob("*")
        if _RESIDUE.search(p.name)
    )


def ensure_mirror(url: str, owner: str, repo: str) -> Path:
    """Return the mirror for owner/repo, creating it (bare, never-prune) lazily.

    Every build runs in a FRESH staging repo (``.<repo>.git.build-<random>``
    beside the target) and is renamed into place only when complete and
    clean, so a half-built mirror is never visible to ``--reference-if-able``.
    The never-prune config is written into the staging repo BEFORE the fetch,
    so no object ever lives in a repo that could prune it.

    Interrupted builds are NOT resumed: the terminal tool SIGTERMs then
    SIGKILLs a timed-out command, and a killed ``git fetch`` leaves tmp_pack_*
    files and ref/config locks that git never reuses. Promoting such a repo
    would bake the residue into a precious (unprunable) mirror, and a stale ref
    lock would fail every later fetch. So the next builder, under the flock,
    discards every dead staging repo and starts from an empty one; a build
    that fails in-process is discarded the same way before the error surfaces.
    """
    mirror = mirror_path(owner, repo)
    mirror.parent.mkdir(parents=True, exist_ok=True)
    with _mirror_lock(mirror):
        if (mirror / "objects").is_dir():
            return mirror
        _discard_dead_builds(mirror.parent, repo)
        import tempfile

        staging = Path(tempfile.mkdtemp(prefix=_build_prefix(repo), dir=mirror.parent))
        try:
            _must(_git("init", "--bare", "--quiet", str(staging)), f"init of {staging}")
            configure_mirror(staging, strip_userinfo(url))
            # Fetch from the URL as given (it may carry credentials) without
            # persisting it: remote.origin.url above is the stripped form.
            _must(
                _git("--git-dir", str(staging), "fetch", "--quiet", "--tags", url,
                     "+refs/heads/*:refs/heads/*"),
                f"mirror fetch of {strip_userinfo(url)}",
            )
            _set_head(staging, url)
            left = _residue(staging)
            if left:
                raise RuntimeError(f"mirror build left {left[:3]}; not promoting")
            os.replace(staging, mirror)
        except BaseException:
            _discard_dead_builds(mirror.parent, repo)
            raise
    return mirror


def local_source(url: str) -> Optional[Path]:
    """The directory *url* names when git would take its hard-linking local
    shortcut for it, else ``None``. ``file://`` URLs already use the pack
    transport (git never hard-links them), so they are not "local" here."""
    url = (url or "").strip()
    if not url or "://" in url or parse_fleet_repo(url) is not None:
        return None
    path = Path(url).expanduser()
    return path if path.is_dir() else None


def _source_origin(path: Path) -> str:
    res = _git("-C", str(path), "config", "--get", "remote.origin.url")
    return res.stdout.strip() if res.returncode == 0 else ""


# Options that already say how much history or which branches to fetch.
_BRANCH_CHOICE = ("--single-branch", "--no-single-branch", "--depth=", "--shallow-since=", "--shallow-exclude=")


def one_branch_opts(url: str, git_opts: Sequence[str]) -> list:
    """What ``hermes kanban clone`` adds so a fleet clone fetches one branch: every branch (1,837 on hermes-home,
    2026-12-27) cost 3 to 5 s a clone. Empty for another repo, or when the caller chose; ``--no-single-branch``
    asks for all of them."""
    if parse_fleet_repo(url) is None or any(o.startswith(_BRANCH_CHOICE) for o in git_opts):
        return []
    return ["--single-branch", *([] if "--no-tags" in git_opts else ["--no-tags"])]


def finish_one_branch(dest: Path, git_opts: Sequence[str]) -> None:
    """Make a clone that got :func:`one_branch_opts` behave like a full one from here on: ``git fetch origin <b>``
    writes ``origin/<b>`` and a fetch follows tags (unless the caller said ``--no-tags``). A clone of another branch
    also gets the default branch, which diffs, rebases and the worktree cache's template read as ``origin/main``."""
    def git(*args: str) -> str:
        res = _git("-C", str(dest), *args)
        _must(res, f"git {args[0]} in {dest}")
        return res.stdout.strip()

    remote = git("remote")
    git("config", f"remote.{remote}.fetch", f"+refs/heads/*:refs/remotes/{remote}/*")
    if "--no-tags" not in git_opts:
        git("config", "--unset", f"remote.{remote}.tagOpt")
    if any(o.startswith("--branch=") for o in git_opts):
        head = re.search(r"^ref:\s+refs/heads/(\S+)\s+HEAD$", git("ls-remote", "--symref", remote, "HEAD"), re.MULTILINE)
        if head:
            git("fetch", "--quiet", "--no-tags", remote, f"+refs/heads/{head[1]}:refs/remotes/{remote}/{head[1]}")
            git("remote", "set-head", remote, head[1])
    print(f"kanban clone: fetched one branch; for another: git fetch {remote} <branch> (every branch: clone with "
          "--no-single-branch)", file=sys.stderr)


def clone(url: str, dest: Optional[str] = None, git_opts: Sequence[str] = ()) -> int:
    """Clone *url* into *dest*, borrowing objects from a fleet mirror if any.

    *git_opts* are git-clone options forwarded verbatim (``--depth=1``,
    ``--filter=blob:none``, ``--no-checkout``, ``--branch=x``, ...).

    A mirror failure never fails the clone: ``--reference-if-able`` tolerates
    a missing mirror, so the worst case is an ordinary clone plus a warning on
    stderr.
    """
    dest = dest or default_dest(url)
    cmd = ["git", "clone"]
    opts = list(git_opts)
    mirror_url = url
    local = local_source(url)
    if local is not None:
        # Never hard-link a local source's packs (see module docstring).
        cmd.append("--no-local")
        mirror_url = _source_origin(local)
    fleet = parse_fleet_repo(mirror_url)
    if fleet is not None:
        owner, repo = fleet
        try:
            mirror = ensure_mirror(mirror_url, owner, repo)
            cmd += ["--reference-if-able", str(mirror)]
            # A partial clone ignores the reference: git fetches every object
            # the filter keeps instead of borrowing it. Measured on hermes-home:
            # --filter=blob:none + reference = 170 MB of objects, reference
            # alone = 1.2 MB. With a mirror the filter only makes it bigger.
            dropped = [o for o in opts if o.startswith("--filter=")]
            if dropped:
                opts = [o for o in opts if o not in dropped]
                print(
                    f"kanban clone: ignoring {' '.join(dropped)} -- a filtered clone "
                    "cannot borrow from the fleet mirror, and the mirror already "
                    "holds every object",
                    file=sys.stderr,
                )
        except Exception as exc:  # noqa: BLE001 - degrade to a plain clone
            print(
                f"kanban clone: mirror unavailable ({exc}); cloning without it",
                file=sys.stderr,
            )
    cmd += opts
    cmd += ["--", url, dest]
    rc = subprocess.run(cmd, check=False, env=_git_env()).returncode
    if rc == 0:
        try:
            arm_fleet_prepush(Path(dest), mirror_url)
        except Exception as exc:  # noqa: BLE001 - the clone itself succeeded
            print(f"kanban clone: pre-push hook NOT armed ({exc})", file=sys.stderr)
    return rc


# --- skills-shared/ in a hermes-home clone (card t_75fda1c5) -----------------
#
# hermes-home does not track skills-shared/: on the live tree it is a nested clone of hermes-skills, a real
# directory (hermes-home config/external-roots.json), and CI places one too. A clone without it turned home's
# tests red. A symlink will not do: home code that resolves its own path then leaves the checkout.

HOME_REPO = ("ANG-Ventures", "hermes-home")
SKILLS_REPO = "hermes-skills"
SKILLS_DIR = "skills-shared"
# Written into the placed clone: the commit it was placed at. The kanban survivor reads it to tell a copy
# nobody worked in from a nested repository that holds work.
PLACED_AT = "hermes.placedAt"
# hermes-home's other untracked roots its tests import: hermes-browsers at the commit this home file pins, at the same
# paths (card t_499005ff). Real files, as CI places them; home ignores the three paths.
BROWSERS_REPO = "hermes-browsers"
BROWSERS_PIN = Path("config") / "hermes-browsers.pin"
BROWSERS_ROOTS = ("scripts/browsers", "scripts/browsers-gw", "fleet/browsers")


def sibling_url(url: str, repo: str) -> Optional[str]:
    """*repo*'s URL in the form *url* names hermes-home in (a local source: its origin's), else ``None``."""
    local = local_source(url)
    url = (_source_origin(local) if local is not None else url).strip()
    match = _GITHUB_URL.match(url)
    if not match or not _same_repo(parse_fleet_repo(url), HOME_REPO):
        return None
    return url[:match.start("repo")] + repo + url[match.end("repo"):]


def place_browsers(url: str, home: Path) -> None:
    """Move hermes-browsers' roots at *home*'s pin into *home*. The clone they come from is made inside ``.git`` and
    deleted, so no nested repository is left for the survivor code to refuse."""
    import tempfile

    pin = (home / BROWSERS_PIN).read_text(encoding="utf-8-sig").strip()
    with tempfile.TemporaryDirectory(prefix="browsers-", dir=home / ".git") as tmp:
        made = Path(tmp) / BROWSERS_REPO
        if clone(url, str(made), ["--quiet", "--no-checkout", "--single-branch", "--no-tags"]) != 0:
            raise RuntimeError("git clone failed")
        _must(_git("-C", str(made), "checkout", "--quiet", "--detach", pin), f"checkout of {BROWSERS_PIN} {pin}")
        for root in BROWSERS_ROOTS:
            os.replace(made / root, home / root)


def mark_placed(dest: Path) -> None:
    head = _git("-C", str(dest), "rev-parse", "HEAD")
    _must(head, f"reading HEAD of {dest}")
    _must(_git("-C", str(dest), "config", PLACED_AT, head.stdout.strip()), f"marking {dest}")


def placed_untouched(repo: Path, git: Callable[..., subprocess.CompletedProcess],
                     clean: Callable[[Path], bool]) -> bool:
    """True for a placed ``skills-shared`` nobody has worked in: *clean* says so of its files, and it has no commit,
    branch, tag or stash beyond the commit it was placed at and the remote's main. Any doubt is False, and the
    survivor code then treats it as any nested repository. *git* and *clean* are the survivor's own readers."""
    if repo.name != SKILLS_DIR:
        return False
    try:
        placed = git(repo, "config", "--local", "--get", PLACED_AT, check=False)
        sha = placed.stdout.decode().strip()
        if placed.returncode or not sha:
            return False
        own = git(repo, "rev-list", "-n1", "HEAD", "--exclude=refs/remotes/*", "--all",
                  "--not", sha, "--remotes=*/main", check=False)
        return own.returncode == 0 and not own.stdout.strip() and clean(repo)
    except (OSError, ValueError, subprocess.SubprocessError):   # SurvivorUnavailable is a ValueError
        return False


# --- fleet pre-push chain (card t_a8f5c76b) ---------------------------------
#
# ``git clone`` copies no hooks, and only the fleet root sets core.hooksPath.
# So a worker's clone of the fleet root's own repo (hermes-home) pushed
# without the root's pre-push chain. On 10-18/19, 4 PRs pushed that way were
# refused at land with rc 42 PROSE_IN_PR, a check scripts/prose-in-pr-prepush.py
# in that chain would have made at push time. The clone now gets a pre-push shim
# that execs the root's chain, and worktrees of the clone share it.

HOOKS_ROOT_ENV = "HERMES_KANBAN_HOOKS_ROOT"
ROOT_PREPUSH = Path("scripts") / "git-hooks" / "pre-push"
SHIM_MARKER = "hermes kanban clone: fleet pre-push chain"


def hooks_root() -> Path:
    override = os.environ.get(HOOKS_ROOT_ENV, "").strip()
    if override:
        return Path(override)
    from hermes_constants import get_default_hermes_root

    return get_default_hermes_root()


def _same_repo(a: Optional[Tuple[str, str]], b: Optional[Tuple[str, str]]) -> bool:
    if a is None or b is None:
        return False
    strip = lambda r: r[:-4] if r.lower().endswith(".git") else r  # noqa: E731
    return a[0] == b[0] and strip(a[1]).lower() == strip(b[1]).lower()


def prepush_shim(target: Path) -> str:
    t = str(target).replace("'", "'\\''")
    return (
        "#!/bin/sh\n"
        f"# {SHIM_MARKER} (card t_a8f5c76b). Runs the fleet root's pre-push gates\n"
        "# (prose-in-pr rc 42, merge-resolution, ...) for this clone and its worktrees.\n"
        f"hook='{t}'\n"
        'if [ ! -f "$hook" ]; then\n'
        '  echo "pre-push: $hook missing; refusing the push (fleet pre-push chain cannot run)" >&2\n'
        "  exit 1\n"
        "fi\n"
        'exec /bin/bash "$hook" "$@"\n'
    )


def arm_fleet_prepush(dest: Path, url: str) -> Optional[Path]:
    """Write ``<dest>/.git/hooks/pre-push`` -> the fleet root's chain when *url*
    is the fleet root's own repo. Returns the hook path, or None when not armed.

    Leaves the clone alone when it is another repo, when the root has no chain,
    or when the clone already resolves a core.hooksPath or a pre-push hook.
    """
    root = hooks_root()
    target = root / ROOT_PREPUSH
    origin = _git("-C", str(root), "config", "--get", "remote.origin.url")
    if origin.returncode != 0 or not _same_repo(parse_fleet_repo(origin.stdout.strip()), parse_fleet_repo(url)):
        return None
    if not target.is_file():
        return None
    hp = _git("-C", str(dest), "config", "--get", "core.hooksPath")
    if hp.returncode == 0 and hp.stdout.strip():
        print(f"kanban clone: core.hooksPath={hp.stdout.strip()} is set; fleet pre-push NOT armed",
              file=sys.stderr)
        return None
    gd = _git("-C", str(dest), "rev-parse", "--path-format=absolute", "--git-common-dir")
    _must(gd, f"locating the git dir of {dest}")
    hook = Path(gd.stdout.strip()) / "hooks" / "pre-push"
    if hook.exists():
        return None
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(prepush_shim(target), encoding="utf-8")
    hook.chmod(0o755)
    return hook
