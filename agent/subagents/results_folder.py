"""``results_folder``: the files one delegate_task child asks to keep after its run (t_2151602b).

A child's own workspace is temporary (a pool host's is deleted days after the run). A task that names a results folder
gets ``<hermes_home>/cache/delegation-results/<name>-<stamp>-<id>/`` on this host. A child whose commands run here
writes straight into it. Any other child writes to a folder beside its commands, copied here before its lease ends.
The limits bound that copy; files
a child wrote here are the originals, so going over is reported and nothing is deleted before the age prune.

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
_SCAN_LINES = 1000  # limit-reason: a child may write a whole checkout; smallest first, so no pick is ever cut off
_COMMAND_TIMEOUT_S = 60
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SIZE_LINE = re.compile(r"\s*(\d+) \./(.+)")
_COUNT_LINE = re.compile(r"files:\s*(\d+)")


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
    over = "" if work == str(kept) else ", smallest kept first; symbolic links are not kept"
    return (f"\n\n[results folder] Write every file your caller must keep under {work} (create it if missing). It is "
            f"kept for {KEEP_DAYS} days after you end and listed in your result; your other files may be deleted. "
            f"Limit: {MAX_BYTES // (1024 * 1024)} MB and {MAX_FILES} files in total{over}. "
            "Write each file as soon as it has content.")


def collect(child: Any) -> Optional[dict[str, Any]]:
    """Bring a finished child's folder home once and describe it; None when the child has none. Never raises."""
    folder = getattr(child, "_results_folder", None)
    if not isinstance(folder, ResultsFolder):
        return None
    if folder.report is None:
        try:
            dropped, count = [], 0
            if folder.remote:
                with _child_shell(child, folder.lease):
                    dropped, count = _fetch(folder)
            folder.report = _describe(folder, dropped, count)
        except Exception as exc:  # health: allow BLE001 -- any backend or disk fault becomes the report's error line
            logger.warning("delegate results folder %s not collected", folder.kept, exc_info=True)
            folder.report = {"path": str(folder.kept), "error": _failure(folder, exc)}
    return folder.report


def attach(entry: dict[str, Any], child: Any) -> None:
    """Put the child's kept files on its result entry, and what a pool child left in its workspace."""
    from tools.delegate_pool_placement import hand_back
    report = collect(child)
    if report is not None:
        entry["results_folder"] = report
    left = hand_back(getattr(child, "_pool_lease", None))
    if left:
        entry["workspace_left"] = left


def _failure(folder: ResultsFolder, exc: Exception) -> str:
    why = " ".join(f"{type(exc).__name__}: {exc}".split())[:300]
    if not folder.remote:
        return f"the folder could not be read ({why})"
    if folder.lease is None:
        return f"the files were not copied ({why}); they may still be at {folder.work} on the child's terminal"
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


def _files(top: Path) -> dict[str, int]:
    """``{relative name: size}`` of the regular files, without following any link."""
    if top.is_symlink():
        raise OSError(f"{top} was replaced by a link")
    sizes = {}
    for base, _dirs, names in os.walk(top):
        for path in (Path(base, name) for name in names):
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                sizes[path.relative_to(top).as_posix()] = info.st_size
    return sizes


def _run(env: Any, script: str) -> str:
    """*script*'s output; raises unless it ran to its end."""
    marker = f"__HERMES_RESULTS_{uuid.uuid4().hex[:12]}__"
    result = env.execute(f"( {script} ) && echo {marker}", timeout=_COMMAND_TIMEOUT_S, rewrite_compound_background=False)
    output = result.get("output") or ""
    if int(result.get("returncode") or 0) != 0 or marker not in output:
        raise RuntimeError(f"command failed on the child's terminal: {output.strip()[-200:] or 'no output'}")
    return output


def _fetch(folder: ResultsFolder) -> tuple[list[str], int]:
    """Copy the child's files within the limits into ``kept``; returns ``(names left out, how many were)``.

    The names can be fewer than the count: the listing stops at ``_SCAN_LINES``.
    """
    env, work = _env(folder.task_id), shlex.quote(folder.work)
    listing = _run(env, f"if [ -d {work} ]; then cd {work} && echo \"files: $(find . -type f | wc -l)\" && "
                        f"find . -type f -exec wc -c {{}} + | sort -n | head -n {_SCAN_LINES}; fi").splitlines()
    sizes = {m[2]: int(m[1]) for m in map(_SIZE_LINE.fullmatch, listing) if m}
    count = next((int(m[1]) for m in map(_COUNT_LINE.fullmatch, listing) if m), 0)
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
    dropped = sorted(set(sizes) - set(names))
    return dropped, max(count - len(names), len(dropped))


def _unpack(archive: Path, top: Path, names: set[str]) -> None:
    """Write the asked-for files only: the names and the archive come from a machine the child controls."""
    for name in names:
        if name.startswith("/") or ".." in PurePosixPath(name).parts:
            raise ValueError(f"file name {_shown(name)!r} points outside the folder")
    missing, room = set(names), MAX_BYTES
    with tarfile.open(archive, "r:") as tar:  # never a compressed one: it could unpack to any size
        for member in tar:
            name = member.name.removeprefix("./")
            # A second name of one file is stored as a hard link; extractfile reads its content from this archive.
            source = tar.extractfile(member) if (member.isreg() or member.islnk()) and name in missing else None
            if source is None:
                continue
            data = source.read(room + 1)
            room -= len(data)
            if room < 0:
                raise RuntimeError(f"the copy holds more than {MAX_BYTES} bytes")
            target = top / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            missing.discard(name)
    if missing:
        raise RuntimeError(f"{len(missing)} file(s) missing from the copy, first {min(missing)!r}")


def _shown(name: str) -> str:
    return "".join(c if c.isprintable() else "?" for c in name)[:200]


def _describe(folder: ResultsFolder, dropped: list[str], dropped_count: int) -> dict[str, Any]:
    sizes = _files(folder.kept)
    report: dict[str, Any] = {
        "path": str(folder.kept), "file_count": len(sizes), "total_bytes": sum(sizes.values()), "keep_days": KEEP_DAYS,
        "files": [{"name": _shown(n), "bytes": sizes[n]} for n in sorted(sizes)[:_LISTED]],
    }
    if len(sizes) > MAX_FILES or report["total_bytes"] > MAX_BYTES:
        report["over_limit"] = True  # only a child that wrote here: a copy never exceeds the limits
    if dropped_count:
        report["not_kept_count"] = dropped_count
        report["not_kept"] = [_shown(n) for n in dropped[:_LISTED]]
    if folder.remote and folder.lease is None:
        report["terminal_path"] = folder.work
    return report


def lines(entry: dict[str, Any]) -> list[str]:
    """The kept files, then the files left in the workspace, as the parent reads them in a completion message."""
    return [*_kept_lines(entry), *([entry["workspace_left"]] if entry.get("workspace_left") else [])]


def _kept_lines(entry: dict[str, Any]) -> list[str]:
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
    if report.get("over_limit"):
        out.append(f"  Over the limit of {MAX_BYTES // (1024 * 1024)} MB and {MAX_FILES} files; nothing was deleted.")
    if report.get("not_kept_count"):
        names = report.get("not_kept") or []
        more = report["not_kept_count"] - len(names)
        out.append(f"  NOT kept, {report['not_kept_count']} file(s) over the limit or unreadable: "
                   + ", ".join([*names, *([f"and {more} more"] if more > 0 else [])]))
    return out
