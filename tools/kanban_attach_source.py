"""The bytes of a ``kanban_attach`` ``path``: read where the agent's terminal runs, for a board on this computer
(``tools.kanban_tools``) or on another one (``hermes_cli.kanban_coordinator.tool_door``)."""
from __future__ import annotations

import base64
import hashlib
import os
import tempfile
from pathlib import Path
from typing import Optional

from hermes_cli import kanban_db as kb


class Unreadable(Exception):
    """The file was not read; nothing is stored."""


def _read_attach_source_path(raw: str, max_bytes: int) -> bytes:
    """Read a ``kanban_attach`` source file from the host filesystem: absolute path
    (after ``~`` expansion) to a regular file, so the result never depends on the
    process cwd. Reads at most ``max_bytes + 1`` bytes: an oversize file is then
    rejected by ``store_attachment_bytes``'s own cap without being buffered whole."""
    # Never strip: ``/tmp/report `` and ``/tmp/report`` are different files,
    # and stripping would attach the second while reporting success (C6).
    expanded = os.path.expanduser(raw)
    if not os.path.isabs(expanded):
        raise ValueError(f"path must be absolute: {raw!r}")
    if not os.path.isfile(expanded):
        raise ValueError(f"not a regular file: {expanded}")
    with open(expanded, "rb") as fh:
        return fh.read(max_bytes + 1)


def _read_attach_backend_path(raw: str, max_bytes: int, task_id: str) -> bytes:
    """Read a ``kanban_attach`` source file where the agent's terminal runs (ssh pool host,
    container), through the environment ``read_file`` uses. The agent host is never read: the
    same path there may be a different file."""
    from tools.builtin.files.tool import _get_file_ops

    ops = _get_file_ops(task_id)
    expanded = ops._expand_path(raw)
    if not expanded.startswith("/"):
        raise ValueError(f"path must be absolute: {raw!r}")
    with tempfile.TemporaryDirectory(prefix="hermes-attach-") as tmp:
        dest = Path(tmp) / "file"
        ops.env.fetch_file(expanded, dest, max_bytes=max_bytes)
        return dest.read_bytes()


def read_attach_path(source_path: str, turn_task_id: Optional[str]) -> bytes:
    backend = "local"
    try:
        # The terminal's own resolver: per-turn profile scope, config.yaml bridge, kanban
        # placement. It raises when the profile's policy refuses a terminal.
        from tools.terminal_tool import _get_env_config  # health: allow PLC0415 -- starts the terminal stack
        backend = _get_env_config()["env_type"]
        if backend == "local":
            return _read_attach_source_path(source_path, kb.KANBAN_ATTACHMENT_MAX_BYTES)
        return _read_attach_backend_path(source_path, kb.KANBAN_ATTACHMENT_MAX_BYTES, turn_task_id or "default")
    except Exception as e:  # health: allow BLE001 -- a backend that cannot start raises its own types
        where = "" if backend == "local" else f" on the {backend!r} terminal backend"
        raise Unreadable(f"cannot read path{where}: {e}; nothing stored") from e


def path_as_bytes(args: dict, turn_task_id: Optional[str]) -> dict:
    """``kanban_attach`` arguments with ``path`` read here and sent as bytes, under the caller's digest if it gave one."""
    data = read_attach_path(args["path"], turn_task_id)
    sent = {"filename": os.path.basename(os.path.expanduser(args["path"])),
            "expected_sha256": hashlib.sha256(data).hexdigest(), **{k: v for k, v in args.items() if v is not None}}
    del sent["path"]
    return {**sent, "content_base64": base64.b64encode(data).decode()}
