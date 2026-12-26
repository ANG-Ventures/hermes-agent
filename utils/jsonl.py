"""Append-only JSON-lines files read as a table."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from utils.files import file_signature

# path and key field -> (file signature, key -> record)
_CACHE: dict[tuple[str, str], tuple[tuple[int, ...], dict[str, dict[str, Any]]]] = {}
_LOCK = threading.Lock()


def read_keyed_jsonl(path: Path, key: str) -> dict[str, dict[str, Any]]:
    """``{record[key]: record}`` of a JSON-lines file, parsed again only when the file changed.

    The later line wins; a torn line and a record without a string ``key`` are skipped. The dict is the
    caller's, the records in it are shared and must not be changed. Raises ``OSError`` when the file cannot be
    read and ``ValueError`` when it is not UTF-8."""
    with open(path, "rb") as fh:
        signature = file_signature(os.fstat(fh.fileno()))  # before the read: a later append is read next time
        with _LOCK:
            cached = _CACHE.get((str(path), key))
        if cached is None or cached[0] != signature:
            records = {}
            for line in fh.read().decode("utf-8-sig").splitlines():
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and isinstance(record.get(key), str):
                    records[record[key]] = record
            cached = (signature, records)
            with _LOCK:
                _CACHE[str(path), key] = cached
    return dict(cached[1])
