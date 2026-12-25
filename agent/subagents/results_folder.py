"""``results_folder``: the files one delegate_task child asks to keep after its run (t_2151602b).

A child's own workspace can go when its run ends (a pool host's always does). A task that names a results folder
gets ``<hermes_home>/cache/delegation-results/<name>-<stamp>-<id>/`` on this host. A child whose commands run here
writes straight into it. Any other child writes to a folder beside its commands, copied here before its lease ends;
when the copy fails, a leased workspace is left on its host instead of being removed.

Kept outside ``cache/delegation`` on purpose: that directory is uploaded to every synced terminal backend.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shlex
import stat
import tarfile
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Optional

logger = logging.getLogger(__name__)

MAX_BYTES = 20 * 1024 * 1024  # limit-reason: verdict tables, logs and patches; a bigger artifact belongs in a push
MAX_FILES = 200  # limit-reason: every name goes on one tar command line
KEEP_DAYS = 14  # twice the live transcripts' retention: a result is read later than its transcript
_LISTED = 20  # limit-reason: names shown to the parent; the folder has them all
_SCAN_LINES = 5000  # limit-reason: bounds the listing of a child that wrote a whole checkout there
_COMMAND_TIMEOUT_S = 60
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SIZE_LINE = re.compile(r"\s*(\d+) \./(.+)")


@dataclass
class ResultsFolder:
    kept: Path                      # on this host
    work: str                       # where the child writes; ``kept`` itself for a child that runs here
    task_id: str
    lease: Any = None               # the child's PoolLease
    report: Optional[dict[str, Any]] = None

    @property
    def remote(self) -> bool:
        return self.work != str(self.kept)


def root(home: Optional[Path] = None) -> Path:
    from hermes_constants import get_hermes_home
    return (home or get_hermes_home()) / "cache" / "delegation-results"


def name_error(task_list: list[dict[str, Any]]) -> Optional[str]:
    """Why a task's ``results_folder`` is refused, before any child is built; None when all are fine."""
    for i, task in enumerate(task_list):
        name = task.get("results_folder")
        if name in (None, ""):
            continue
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            return (f"Task {i} results_folder must be a plain name (letters, digits, '.', '_', '-'; at most 64 "
                    "characters), not a path. Hermes picks the location and reports it.")
    return None


@contextlib.contextmanager
def _child_shell(child: Any, folder_lease: Any) -> Iterator[None]:
    """The scope the child's own commands run in."""
    from agent.subagents.routes import child_profile_scope
    from tools.delegate_pool_placement import bound
    with child_profile_scope(child), bound(folder_lease):
        yield


def _env(task_id: str) -> Any:
    from tools.builtin.files.tool import _get_file_ops
    return _get_file_ops(task_id).env


def prepare(child: Any, task_id: str) -> str:
    """Make the folder of a child that named one and return the text for its goal; ``""`` when it named none."""
    name = getattr(child, "_delegate_results_name", None)
    if not isinstance(name, str) or not name:
        return ""
    from tools.delegate_pool_placement import PoolLease
    from tools.terminal_tool import _get_env_config
    lease = getattr(child, "_pool_lease", None)
    lease = lease if isinstance(lease, PoolLease) else None
    home = getattr(child, "_live_home", None)
    kept = root(home if isinstance(home, Path) else None) / f"{name}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
    work = str(kept)
    if lease is not None:
        work = f"{lease.workspace}/kept-results"
    else:
        with _child_shell(child, None):
            if _get_env_config()["env_type"] != "local":
                env = _env(task_id)
                shared = f"{env.get_temp_dir().rstrip('/')}/hermes-delegation-results"
                # Nothing else prunes this side; the parent shares this terminal and may read it here.
                env.execute(f"find {shlex.quote(shared)} -mindepth 1 -maxdepth 1 -mtime +{KEEP_DAYS} "
                            "-exec rm -rf {} + 2>/dev/null", timeout=_COMMAND_TIMEOUT_S)
                work = f"{shared}/{kept.name}"
    kept.mkdir(parents=True, mode=0o700)
    child._results_folder = ResultsFolder(kept, work, task_id, lease)
    return (f"\n\n[results folder] Write every file your caller must keep under {work} (create it if missing). It is "
            f"kept for {KEEP_DAYS} days after you end and listed in your result; your other files may be deleted. "
            f"Limit: {MAX_BYTES // (1024 * 1024)} MB and {MAX_FILES} files in total, smallest kept first; links are "
            "not kept. Write each file as soon as it has content.")


def collect(child: Any) -> Optional[dict[str, Any]]:
    """Bring a finished child's folder home once and describe it; None when the child has none. Never raises."""
    folder = getattr(child, "_results_folder", None)
    if not isinstance(folder, ResultsFolder):
        return None
    if folder.report is None:
        try:
            if folder.remote:
                with _child_shell(child, folder.lease):
                    dropped = _fetch(folder)
            else:
                dropped = _enforce_limits(folder.kept)
            folder.report = _describe(folder, dropped)
        except Exception as exc:  # health: allow BLE001 -- any backend or disk fault becomes the report's error line
            logger.warning("delegate results folder %s not collected", folder.kept, exc_info=True)
            folder.report = {"path": str(folder.kept), "error": _failure(folder, exc)}
    return folder.report


def attach(entry: dict[str, Any], child: Any) -> None:
    """Put the child's kept files on its result entry; an entry of a child that named no folder is untouched."""
    report = collect(child)
    if report is not None:
        entry["results_folder"] = report


def _failure(folder: ResultsFolder, exc: Exception) -> str:
    why = " ".join(f"{type(exc).__name__}: {exc}".split())[:300]
    if not folder.remote:
        return f"the folder could not be read ({why})"
    if folder.lease is None:
        return f"the files were not copied ({why}); they may still be at {folder.work} on the child's terminal"
    folder.lease.keep_workspace = True
    return f"the files were not copied ({why}); they are left on {folder.lease.host} at {folder.work}"


def _pick(sizes: dict[str, int]) -> list[str]:
    """The names within both limits, smallest first: a big log never costs the verdict table its place."""
    picked, total = [], 0
    for name in sorted(sizes, key=lambda n: (sizes[n], n)):
        total += sizes[name]
        if total > MAX_BYTES or len(picked) == MAX_FILES:
            break
        picked.append(name)
    return picked


def _files(top: Path) -> tuple[dict[str, int], list[str]]:
    """``({relative name: size}, [names that are not regular files])`` without following any link."""
    if top.is_symlink():
        raise OSError(f"{top} was replaced by a link")
    sizes, other = {}, []
    for base, dirs, names in os.walk(top):
        for name in [*names, *(d for d in dirs if os.path.islink(os.path.join(base, d)))]:
            path = Path(base, name)
            rel, info = path.relative_to(top).as_posix(), path.lstat()
            if stat.S_ISREG(info.st_mode):
                sizes[rel] = info.st_size
            else:
                other.append(rel)
    return sizes, other


def _enforce_limits(top: Path) -> list[str]:
    sizes, other = _files(top)
    dropped = sorted(set(sizes) - set(_pick(sizes))) + other
    for name in dropped:
        (top / name).unlink()
    return dropped


def _run(env: Any, script: str) -> str:
    """*script*'s output; raises unless it ran to its end."""
    marker = f"__HERMES_RESULTS_{uuid.uuid4().hex[:12]}__"
    result = env.execute(f"( {script} ) && echo {marker}", timeout=_COMMAND_TIMEOUT_S, rewrite_compound_background=False)
    output = result.get("output") or ""
    if int(result.get("returncode") or 0) != 0 or marker not in output:
        raise RuntimeError(f"command failed on the child's terminal: {output.strip()[-200:] or 'no output'}")
    return output


def _fetch(folder: ResultsFolder) -> list[str]:
    """Copy the child's files within the limits into ``kept``; returns the names left out."""
    env, work = _env(folder.task_id), shlex.quote(folder.work)
    listing = _run(env, f"if [ -d {work} ]; then cd {work} && find . -type f -exec wc -c {{}} + | head -n {_SCAN_LINES}; fi")
    sizes = {m[2]: int(m[1]) for m in map(_SIZE_LINE.fullmatch, listing.splitlines())
             if m and ".." not in PurePosixPath(m[2]).parts}
    names = _pick(sizes)
    if names:
        archive = f"{folder.work}.tar"
        _run(env, f"cd {work} && tar -cf {shlex.quote(archive)} {' '.join(shlex.quote('./' + n) for n in names)}")
        with tempfile.TemporaryDirectory(prefix="hermes-results-") as tmp:
            local = Path(tmp) / "results.tar"
            # A tar header and padding take at most 2 KB a file (4 KB with a long name).
            env.fetch_file(archive, local, max_bytes=MAX_BYTES + 4096 * (MAX_FILES + 5))
            _unpack(local, folder.kept, set(names))
        env.execute(f"rm -f -- {shlex.quote(archive)}", timeout=_COMMAND_TIMEOUT_S)
    return sorted(set(sizes) - set(names))


def _unpack(archive: Path, top: Path, names: set[str]) -> None:
    """Write the asked-for regular files only: the archive comes from a machine the child controls."""
    missing = set(names)
    with tarfile.open(archive) as tar:
        for member in tar:
            name = member.name.removeprefix("./")
            source = tar.extractfile(member) if member.isreg() and name in missing else None
            if source is None:
                continue
            target = top / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read())
            missing.discard(name)
    if missing:
        raise RuntimeError(f"{len(missing)} file(s) missing from the copy, first {min(missing)!r}")


def _shown(name: str) -> str:
    return "".join(c if c.isprintable() else "?" for c in name)[:200]


def _describe(folder: ResultsFolder, dropped: list[str]) -> dict[str, Any]:
    sizes, _ = _files(folder.kept)
    report: dict[str, Any] = {
        "path": str(folder.kept), "file_count": len(sizes), "total_bytes": sum(sizes.values()), "keep_days": KEEP_DAYS,
        "files": [{"name": _shown(n), "bytes": sizes[n]} for n in sorted(sizes)[:_LISTED]],
    }
    if dropped:
        report["not_kept_count"] = len(dropped)
        report["not_kept"] = [_shown(n) for n in dropped[:_LISTED]]
    if folder.remote and folder.lease is None:
        report["terminal_path"] = folder.work
    return report


def lines(entry: dict[str, Any]) -> list[str]:
    """The kept files as the parent reads them in a completion message; empty when the child named no folder."""
    report = entry.get("results_folder")
    if not isinstance(report, dict):
        return []
    if report.get("error"):
        return [f"RESULTS FOLDER NOT KEPT: {report['error']}."]
    if not report.get("file_count"):
        out = [f"Results folder: the child wrote no file to keep ({report.get('path')})."]
    else:
        files = report.get("files") or []
        more = report["file_count"] - len(files)
        out = [f"Results folder (kept {report.get('keep_days')} days): {report.get('path')}  "
               f"({report['file_count']} file(s), {report.get('total_bytes')} bytes)",
               *(f"  {f['name']} ({f['bytes']} bytes)" for f in files), *([f"  ... and {more} more"] if more > 0 else [])]
    if report.get("terminal_path"):
        out.append(f"  on the terminal you share with the child: {report['terminal_path']}")
    if report.get("not_kept_count"):
        out.append(f"  NOT kept, {report['not_kept_count']} file(s) over the limit or links: "
                   + ", ".join(report.get("not_kept") or []))
    return out
