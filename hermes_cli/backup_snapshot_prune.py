"""Which old quick snapshots ``hermes update`` may delete.

The property, whole. During ``hermes update`` a snapshot is deleted only if its manifest was read whole, parses, and
says exactly once that this snapshot is an automatic pre-update snapshot with no user label. Anything else (unreadable,
malformed, a duplicated or conflicting flag, a person's label, a field missing or of the wrong type) is kept and named in
the output. Nothing in pruning or its logging can stop the new snapshot from being taken or lose its id.

Known limits, accepted rather than handled:

- The manifest is trusted once it is well formed. An edit that leaves it valid and automatic is believed, and so is
  one made between the read and the delete.
- A snapshot an update took before manifests recorded ``rotated`` (2026-12-26) cannot be told from one a person labelled
  ``pre-update``, so it is kept and named by every update until ``/backup snapshot prune`` or a person removes it.
- A delete that fails part way leaves a partial snapshot. It is named, and the next update decides on what is left of it.
- A line the screen refuses goes to the log; if the log refuses it too, it is lost. Nothing extra is deleted.
- This covers pruning only: a screen or log that fails while the snapshot is still being copied can still fail it.
- Only an ``Exception`` is contained: Ctrl-C or a kill during the prune still ends the update.
- The prunes a person asks for (``/backup snapshot prune``, and the newest-20 rule after a manual snapshot) go by age
  and by the manifest's own record of soundness; they judge no manifest that lacks the record. A folder without a
  manifest.json is not a snapshot to them: it is never deleted and takes no snapshot's place.

Soundness. A snapshot is counted toward retention only when it is a recovery point (:func:`is_sound`). One that is
not (a database copy failed or was left out for its size, or it holds a file a restore refuses) is kept for
salvage, the newest ``SALVAGE_KEEP`` of them, and never takes the slot of a sound one: the last sound snapshot is
not deleted while only unsound ones are newer. A sound one that was asked to leave a file out
(``hermes backup --quick --leave-out``) is counted apart as well: it is no recovery point for that file. During an update a manifest from before the record is judged then.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Optional

from hermes_cli.backup_leased_staging import is_marked, mark_staging
from hermes_cli.backup_leave_out import left_out_on_request
from hermes_cli.backup_restore import snapshot_faults

logger = logging.getLogger(__name__)

SALVAGE_KEEP = 2  # snapshots no restore takes, kept beside the sound ones for `hermes sessions recover`

# Every field ``create_quick_snapshot`` writes, with the exact type an automatic snapshot has there.
_FIELDS = {"id": str, "timestamp": str, "label": str, "rotated": bool, "file_count": int, "total_size": int,
           "files": dict, "failed_dbs": list, "oversized_skipped": list}


@contextmanager
def contained(root: Path) -> Iterator[None]:
    """Run a prune step whose failure, or whose failure to log that failure, must not reach the snapshot."""
    try:
        yield
    except Exception:
        with suppress(Exception):  # a logging handler can raise too, e.g. on a closed stderr
            logger.warning("Snapshot prune stopped in %s", root, exc_info=True)


def _newest_mtime(path: Path) -> Optional[float]:
    """Newest lstat mtime over path and everything under it; None when any entry is unreadable."""
    try:
        newest = path.lstat().st_mtime
        for dirpath, dirnames, filenames in os.walk(path, onerror=_raise_walk_error):
            for name in dirnames + filenames:
                newest = max(newest, os.lstat(os.path.join(dirpath, name)).st_mtime)
    except OSError:
        return None
    return newest


def _raise_walk_error(exc: OSError) -> None:
    raise exc


def _say(line: str) -> None:
    try:
        print(line)
    except (OSError, ValueError):  # a closed or broken screen, or a name it cannot encode
        with suppress(Exception):
            logger.warning("Could not print: %s", line.strip())


def _once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):  # json keeps the last of a repeated key and drops the contradiction
        raise ValueError("a key appears twice")
    return found


def _not_json(constant: str) -> None:
    raise ValueError(f"{constant} is not JSON")  # Python's parser takes NaN and Infinity unless told not to


def why_kept(snap_dir: Path, label: str | None) -> str | None:
    """Why an update must keep ``snap_dir``; None only when its manifest proves an update took it under ``label``."""
    manifest = snap_dir / "manifest.json"
    try:
        if not manifest.is_file():  # also keeps a pipe from blocking the read
            return "manifest.json is missing"
        meta = json.loads(manifest.read_text(encoding="utf-8-sig"), object_pairs_hook=_once, parse_constant=_not_json)
    except OSError:
        return "manifest.json cannot be read"
    except (ValueError, RecursionError):  # RecursionError: nested too deep to parse
        return "manifest.json is damaged"
    if not isinstance(meta, dict):
        return "manifest.json is damaged"
    if meta.get("rotated") is False:
        return "taken by hand"
    if "rotated" not in meta:
        return "manifest.json does not say an update took it"
    if any(type(meta.get(field)) is not kind for field, kind in _FIELDS.items()):
        return "manifest.json is damaged"
    if meta["label"] != label:
        return "it has another label"
    if meta["id"] != snap_dir.name:
        return "renamed or copied"
    return None


def is_sound(snap: Path, judge: Callable[[Path, dict], list[str]] | None = None) -> bool:
    """Whether the snapshot in ``snap`` is a recovery point by its manifest's own record: no database it failed
    to copy or left out for its size, and nothing a restore would refuse (``unrestorable``, what the judge of a
    restore found in it when it was made). A manifest from before that record is judged now by ``judge``; without
    one it counts as sound, as it did. A manifest that cannot be read is not sound."""
    try:
        meta = json.loads((snap / "manifest.json").read_text(encoding="utf-8-sig"))
        faults = meta["unrestorable"] if "unrestorable" in meta else judge(snap, meta["files"]) if judge else []
        return not (meta.get("failed_dbs") or meta.get("oversized_skipped") or faults)
    except (OSError, ValueError, LookupError, TypeError, AttributeError, RecursionError):
        return False


def _slot(snap: Path, judge: Callable[[Path, dict], list[str]] | None) -> str:
    """Which count of :func:`beyond_slots` ``snap`` is in."""
    if not is_sound(snap, judge):
        return "salvage"
    meta = json.loads((snap / "manifest.json").read_text(encoding="utf-8-sig"))
    return "part" if left_out_on_request(meta) else "whole"


def beyond_slots(snaps: Iterable[Path], keep: int, judge: Callable[[Path, dict], list[str]] | None = None) -> Iterator[Path]:
    """Those of ``snaps`` (newest first) to delete: the sound ones (:func:`is_sound`) after the newest ``keep``,
    and those that are not after the newest ``SALVAGE_KEEP``. The two are counted apart, so a snapshot no restore
    takes never has the slot of one a restore does, however many newer ones there are. Nor does one that was asked
    to leave a file out have the slot of a whole one: ``keep`` of those are kept beside them."""
    left = {"whole": keep, "part": keep, "salvage": SALVAGE_KEEP}
    for snap in snaps:
        kind = _slot(snap, judge)
        if left[kind] > 0:
            left[kind] -= 1
        else:
            yield snap


def prune_automatic_snapshots(root: Path, new_id: str, label: str | None, keep: int) -> None:
    """Delete the oldest automatic ``label`` snapshots so ``keep`` sound ones remain (:func:`beyond_slots`; at
    least one, so the last sound one outlives any number of newer unsound ones), counting ``new_id``, which is
    never deleted."""
    automatic, kept, pruned = [], [], []
    for snap in sorted(root.iterdir(), key=lambda p: p.name, reverse=True):
        if snap.name == new_id or snap.name.startswith(".") or snap.name.endswith(".partial") or not snap.is_dir():
            continue
        if reason := why_kept(snap, label):
            kept.append(f"{snap.name} ({reason})")
        else:
            automatic.append(snap)
    for snap in beyond_slots([root / new_id, *automatic], max(keep, 1), snapshot_faults):
        if snap.name == new_id:
            continue
        try:
            shutil.rmtree(snap)
            pruned.append(snap.name)
        except OSError as exc:
            kept.append(f"{snap.name} (could not delete it: {exc})")
    if kept:
        _say(f"  Kept snapshot(s) in {root}: {', '.join(kept)}")
    if pruned:
        _say(f"  Pruned older {label} snapshot(s): {', '.join(pruned)} in {root}")


_QUICK_PARTIAL_MAX_AGE_S = 24 * 3600
_QUICK_PARTIAL_RE = re.compile(r"^\.(?P<id>.+)\.(?P<pid>\d+)\.partial$")


def _pid_alive(pid: int) -> bool:
    """True when the pid exists or cannot be checked (fail closed: keep the partial)."""
    try:
        import psutil

        return bool(psutil.pid_exists(pid))
    except Exception:
        return True


def _sweep_stale_partials(root: Path, max_age_s: float = _QUICK_PARTIAL_MAX_AGE_S, now: Optional[float] = None) -> int:
    """Remove ``.<id>.<pid>.partial`` staging dirs left by a killed quick snapshot. Returns count deleted.

    create_quick_snapshot only clears a staging dir with its own name, so a run killed mid-copy (SIGKILL,
    reboot, OOM) leaves a full-size orphan nothing else removes: 5 partials / 15.2 GiB sat in the Studio's
    state-snapshots for weeks (t_8ca3f9a1). A partial goes only when ALL hold: it is not the newest partial
    (that may be the run in progress), its writer pid is gone, and nothing under it was written for
    ``max_age_s`` (default 24 h). An unreadable tree is kept.
    """
    if not root.is_dir():
        return 0
    now = time.time() if now is None else now
    found: list[tuple[float, Path, int]] = []
    for d in root.iterdir():
        m = _QUICK_PARTIAL_RE.match(d.name)
        if not m or d.is_symlink() or not d.is_dir():
            continue
        newest = _newest_mtime(d)
        if newest is None:
            continue  # unreadable: keep
        found.append((newest, d, int(m.group("pid"))))
    found.sort(key=lambda t: t[0])
    found = found[:-1]  # never the newest partial: it may be the run in progress
    deleted = 0
    for newest, d, pid in found:
        if now - newest < max_age_s or _pid_alive(pid):
            continue
        try:
            shutil.rmtree(d)
            deleted += 1
            logger.info("Removed stale quick-snapshot staging dir %s", d.name)
        except OSError as exc:
            logger.warning("Failed to remove stale staging dir %s: %s", d.name, exc)
    return deleted


def sweep_partials_of_ended_runs(root: Path, home: Path, own: Path) -> None:
    """In a ``home`` prepared for session files, mark ``own`` as this code's (``mark_staging``; publishing takes the mark
    out), then remove every other marked ``.<id>.<pid>.partial`` whose writer is gone, the newest and a young one too. The
    caller holds the home's backup slot, so no other run is making one here, and such a folder holds only copies of what is
    in the home. One without the mark is left to ``_sweep_stale_partials``."""
    if not (home / "sessions" / ".trash").is_dir():
        return
    mark_staging(own)
    for folder in root.iterdir():
        match = _QUICK_PARTIAL_RE.match(folder.name)
        if (match and folder != own and folder.is_dir() and not folder.is_symlink() and is_marked(folder)
                and not _pid_alive(int(match["pid"]))):
            shutil.rmtree(folder, ignore_errors=True)
            logger.info("Removed the staging folder of a snapshot that was killed: %s", folder.name)
