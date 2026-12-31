"""Append-only JSON-lines files read as a table."""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

from utils.files import file_signature

#: Bytes kept from before the parsed end, to tell an appended file from one written anew in place.
_MARK_BYTES = 4096


@dataclass
class _Table:
    signature: tuple[int, int, int, int] = (0, 0, 0, 0)
    end: int = 0          # the bytes before it are whole lines, parsed into ``records``
    mark: bytes = b""     # the last of those bytes
    records: dict[str, dict[str, Any]] = field(default_factory=dict)
    unfinished: dict[str, dict[str, Any]] = field(default_factory=dict)   # of a last line without a newline

    def was_appended_to(self, fh: BinaryIO, signature: tuple[int, int, int, int]) -> bool:
        """The same file, longer, with the last of what was parsed still in its place."""
        (_, size, inode, _), (_, old_size, old_inode, _) = signature, self.signature
        if inode != old_inode or size <= old_size:
            return False
        fh.seek(self.end - len(self.mark))
        return fh.read(len(self.mark)) == self.mark

    def read_on(self, fh: BinaryIO, key: str) -> None:
        fh.seek(self.end)
        data = fh.read()
        parsed = data[:data.rfind(b"\n") + 1]
        text = data.decode("utf-8" if self.end else "utf-8-sig")
        cut = text.rfind("\n") + 1
        whole, self.unfinished = _records(text[:cut], key), _records(text[cut:], key)
        self.records.update(whole)
        self.end += len(parsed)
        self.mark = (self.mark + parsed[-_MARK_BYTES:])[-_MARK_BYTES:]


# path and key field -> what this process has read of the file
_CACHE: dict[tuple[str, str], _Table] = {}
_LOCK = threading.Lock()


def _records(text: str, key: str) -> dict[str, dict[str, Any]]:
    records = {}
    for line in text.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and isinstance(record.get(key), str):
            records[record[key]] = record
    return records


def read_keyed_jsonl(path: Path, key: str) -> dict[str, dict[str, Any]]:
    """``{record[key]: record}`` of a JSON-lines file. A process parses each line once: all readers share the
    records, and a file that grew is read on from its last whole line. A replaced, shortened or rewritten file is
    read whole.

    The later line wins; a torn line and a record without a string ``key`` are skipped. The dict is the
    caller's, the records in it are shared and must not be changed. Raises ``OSError`` when the file cannot be
    read and ``ValueError`` when it is not UTF-8."""
    with _LOCK, open(path, "rb") as fh:   # one parse at a time: a second reader waits and shares it
        signature = file_signature(os.fstat(fh.fileno()))  # before the read: a later append is read next time
        table = _CACHE.get((str(path), key))
        if table is None or table.signature != signature:
            if table is None or not table.was_appended_to(fh, signature):
                table = _Table()
            table.read_on(fh, key)
            table.signature = signature
            _CACHE[str(path), key] = table
        return {**table.records, **table.unfinished}
