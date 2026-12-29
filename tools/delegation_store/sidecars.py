"""Files beside the registry that held the full bodies of settled records, before D3-20. Read only: an imported record
whose ``offloaded`` stub names such a file gets its result from it."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

SIDECAR_ID_UNSAFE = re.compile(r"[^A-Za-z0-9_.:-]")
#: What a batch result says about children that fell back from the pool to this host (delegate_pool_placement).
PLACEMENT_KEYS = ("placement_warning", "local_fallbacks")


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
