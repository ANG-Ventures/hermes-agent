"""Bodies of settled delegation records, one file each beside the registry, and the stubs that replace them."""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: Characters kept of each offloaded free-text field (summary, error, goal).
OFFLOAD_PREVIEW_CHARS = 300
# errnos meaning "this platform/filesystem cannot fsync a directory", not an I/O failure.
_DIR_FSYNC_UNSUPPORTED = frozenset(
    e for e in (getattr(errno, n, None) for n in ("EINVAL", "ENOTSUP", "EOPNOTSUPP", "EBADF"))
    if e is not None)


def fsync_directory(directory: Path) -> bool:
    """fsync ``directory`` so a rename inside it is durable. True when synced or when the platform
    cannot fsync a directory at all (Windows, EINVAL/ENOTSUP); False on any real error (EIO...)."""
    if os.name == "nt":
        return True
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
    except OSError as exc:
        if exc.errno in _DIR_FSYNC_UNSUPPORTED:
            return True
        logger.warning("could not open %s to fsync it", directory, exc_info=True)
        return False
    try:
        os.fsync(dir_fd)
    except OSError as exc:
        if exc.errno in _DIR_FSYNC_UNSUPPORTED:
            return True
        logger.warning("directory fsync failed for %s", directory, exc_info=True)
        return False
    finally:
        os.close(dir_fd)
    return True


SIDECAR_ID_UNSAFE = re.compile(r"[^A-Za-z0-9_.:-]")


def sidecar_dir(path: Path) -> Path:
    """Where offloaded record bodies live: ``<registry>.sidecars/`` next to the registry."""
    return path.with_name(f"{path.name}.sidecars")


def sidecar_path(path: Path, delegation_id: str) -> Path:
    safe = SIDECAR_ID_UNSAFE.sub("_", str(delegation_id))[:200] or "_"
    return sidecar_dir(path) / f"{safe}.json"


def read_sidecar(path: Path, record: Any) -> bytes | None:
    """The bytes of the file an ``offloaded`` stub points at, or None (missing / hash mismatch)."""
    marker = record.get("offloaded") if isinstance(record, dict) else None
    if not isinstance(marker, dict) or not isinstance(marker.get("sidecar"), str):
        return None
    try:
        raw = (path.parent / marker["sidecar"]).read_bytes()
    except OSError:
        return None
    return raw if hashlib.sha256(raw).hexdigest() == marker.get("sha256") else None


def parse_sidecar(raw: bytes | None) -> dict[str, Any] | None:
    try:
        full = json.loads(raw.decode("utf-8")) if raw is not None else None
    except ValueError:
        return None
    return full if isinstance(full, dict) else None


def read_offloaded_record(path: Path, record: dict[str, Any]) -> dict[str, Any] | None:
    """The full record an ``offloaded`` stub points at, or None (missing / hash mismatch)."""
    return parse_sidecar(read_sidecar(path, record))


_PREVIEW_END = re.compile(r"\.\.\. \[(\d{1,12}) chars offloaded\]\Z")


def preview(value: Any) -> Any:
    """``value`` cut to ``OFFLOAD_PREVIEW_CHARS``; a preview cut again still counts from the original text."""
    if isinstance(value, str) and len(value) > OFFLOAD_PREVIEW_CHARS:
        cut = _PREVIEW_END.search(value)
        length = cut.start() + int(cut[1]) if cut else len(value)
        return value[:OFFLOAD_PREVIEW_CHARS] + f"... [{length - OFFLOAD_PREVIEW_CHARS} chars offloaded]"
    return value


#: What a batch result says about children that fell back from the pool to this host (delegate_pool_placement).
PLACEMENT_KEYS = ("placement_warning", "local_fallbacks")
_PREVIEW_CHILD_FIELDS = ("task_index", "status", "summary", "error", "model", "role", "goal",
                         "exit_reason", "api_calls", "duration_seconds", "placement", "results_folder", "workspace_left")
_PREVIEW_RESULT_FIELDS = ("status", "summary", "error", "exit_reason", "api_calls",
                          "duration_seconds", "total_duration_seconds", "model", *PLACEMENT_KEYS)


def preview_result(result: Any) -> Any:
    """``terminal.result`` reduced to its scalar facts + per-child previews (still a dict, so
    canonical_terminal accepts it)."""
    if not isinstance(result, dict):
        return result
    out = {k: preview(result[k]) for k in _PREVIEW_RESULT_FIELDS if k in result}
    children = result.get("results")
    if isinstance(children, list):
        out["results"] = [
            {k: preview(child[k]) for k in _PREVIEW_CHILD_FIELDS if k in child}
            if isinstance(child, dict) else None
            for child in children
        ]
    out["preview"] = True
    return out


def preview_source(source: Any) -> Any:
    """``source`` reduced to what a listing shows (kind, goals, roles). Only a settled record is
    offloaded: nothing re-dispatches it, and the sidecar keeps the full spec."""
    if not isinstance(source, dict):
        return source
    out = {"kind": source["kind"]} if "kind" in source else {}
    if isinstance(source.get("tasks"), list):
        out["tasks"] = [{k: preview(task[k]) for k in ("goal", "role") if k in task}
                        for task in source["tasks"] if isinstance(task, dict)]
    return out


def preview_execution(execution: Any) -> Any:
    """The ``execution`` fields still read on a settled record: listing, runtime and detached-child checks."""
    if not isinstance(execution, dict):
        return execution
    return {k: execution[k] for k in ("model", "provider", "runtime", "detached") if k in execution}


def sidecar_body(record: dict[str, Any]) -> bytes | None:
    try:
        # ensure_ascii=True: pure ASCII escapes a lone surrogate too, so the strict UTF-8
        # read in read_offloaded_record always decodes what was written (Prism).
        return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    except (TypeError, ValueError):
        return None


def prepare_sidecar_dir(path: Path) -> bool:
    """The sidecar directory's own entry in the registry's parent must be durable before any stub
    replaces a full record; otherwise a crash can lose the directory and every body in it."""
    try:
        sidecar_dir(path).mkdir(mode=0o700, exist_ok=True)
    except OSError:
        logger.warning("async_delegation_offload_failed sidecar_dir=%s", sidecar_dir(path), exc_info=True)
        return False
    return fsync_directory(path.parent)


def write_sidecar(target: Path, body: bytes) -> bool:
    """Write ``body`` to ``target`` atomically and durably; False (logged) when it could not."""
    try:
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(body)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, target)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        return fsync_directory(target.parent)
    except OSError:
        logger.warning("async_delegation_offload_failed sidecar=%s", target, exc_info=True)
        return False


def unlink_unreferenced(path: Path, registry: dict[str, Any], queued: list[str]) -> None:
    """Delete the ``queued`` sidecars that the committed ``registry`` no longer references.

    A same-id record offloaded later in the same transaction reuses the queued path (Prism c41dd8d3a75b)."""
    referenced = {
        str(path.parent / r["offloaded"]["sidecar"])
        for r in registry.get("records", {}).values()
        if isinstance(r, dict) and isinstance(r.get("offloaded"), dict)
        and isinstance(r["offloaded"].get("sidecar"), str)
    }
    for sidecar in set(queued) - referenced:
        with contextlib.suppress(OSError):
            Path(sidecar).unlink()
