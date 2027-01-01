"""``hermes backup --quick --leave-out <name>``: a state file the caller already holds a good copy of is not copied.

The snapshot's manifest names it under ``left_out_on_request``, apart from ``failed_dbs`` (a database that should be in
the snapshot and is not) and ``left_out`` (an unreadable old copy beside a database). The key is absent when nothing
was left out this way. A restore leaves the home's own file as it is, and says so.

A full backup leaves out the conversation stores of named profiles: ``left_out_record`` and ``print_left_out`` say so.
One that is incomplete says that too (``archive_comment``), and ``hermes import --keep-host`` refuses it.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from agent.redact_approval_display import sanitize_command_for_display
from hermes_cli.home_data_layout import PROFILE_HISTORY_STORES

_KEY = "left_out_on_request"
# In an undo point: the profiles the agent had and those introduced by this transfer. It tells an undo point from any
# other archive, so a plain restore does not write it into a home and a backup of a home that has one leaves it out.
UNDO_MANIFEST = ".keep-host-profiles.json"
# One store in two files: a snapshot with jobs.json alone would clear the live rows of the other at restore.
_CRON_PAIR = frozenset({"cron/jobs.json", "cron/runtime_state.db"})


def names_to_leave_out(asked: Iterable[str], known: tuple[str, ...]) -> list[str]:
    """The files of ``known`` a quick snapshot does not take when ``asked`` to leave some out. ``ValueError`` for a
    name that is not one of them: a typo would otherwise copy the file the caller meant to spare."""
    wanted = set(asked)
    if unknown := sorted(wanted.difference(known)):
        raise ValueError(f"not a file of a quick snapshot: {', '.join(unknown)} (choose from {', '.join(known)})")
    if wanted & _CRON_PAIR:
        wanted |= _CRON_PAIR
    return [name for name in known if name in wanted]


def manifest_record(names: list[str]) -> dict[str, list[str]]:
    """What the manifest says of ``names``; nothing when there are none."""
    return {_KEY: names} if names else {}


def left_out_on_request(meta: dict[str, Any]) -> list[str]:
    """The files the snapshot with the manifest ``meta`` was asked to leave out."""
    names = meta.get(_KEY)
    return [name for name in names if isinstance(name, str)] if isinstance(names, list) else []


def say_left_alone(meta: dict[str, Any]) -> None:
    """At a restore: name each file the snapshot was asked to leave out."""
    for name in left_out_on_request(meta):
        print(f"  Snapshot restore: {name} was left out of this snapshot on request; the home's own was not changed")


_LEFT_OUT_HEADER = "Not in this backup: conversation history of named profiles"


def left_out_record(hermes_root: Path) -> bytes:
    """The conversation stores a full backup of *hermes_root* leaves out, as the archive's zip comment; ``b""`` for
    none. A comment, not a member: every release's import would write a member into the restored home.

    Unprintable characters are escaped: raw ``PK\\x05\\x06`` in a comment reads as the zip's end record, and the
    whole archive is then refused."""
    stores = sorted(path.relative_to(hermes_root).as_posix() for name in PROFILE_HISTORY_STORES
                    for path in hermes_root.glob(f"profiles/[!.]*/{name}") if path.is_file())
    lines = ("".join(c if c.isprintable() else ascii(c)[1:-1] for c in store) for store in stores)
    return "\n".join((_LEFT_OUT_HEADER, *lines)).encode() if stores else b""


_INCOMPLETE = "Incomplete backup: "


def archive_comment(left_out: bytes, errors: list[str]) -> bytes:
    """The zip comment of a full backup: *left_out* (:func:`left_out_record`), after a line that marks the archive when
    *errors* names files it should hold and does not. First, so a long list never cuts it off."""
    mark = f"{_INCOMPLETE}{len(errors)} file(s) could not be added".encode() if errors else b""
    return b"\n".join(filter(None, (mark, left_out)))


def incomplete_mark(comment: bytes) -> str:
    """What :func:`archive_comment` said of an incomplete archive; ``""`` for any other. Only the count is taken from
    *comment*: anyone can write one, and this is printed to a terminal."""
    if not comment.startswith(_INCOMPLETE.encode()):
        return ""
    count = re.match(rb"(\d{1,9}) file", comment[len(_INCOMPLETE):])
    return f"{_INCOMPLETE}{count[1].decode() if count else 'some'} file(s) could not be added"


def refuse_incomplete(args: Any, comment: bytes) -> None:
    """End ``hermes import --keep-host`` of an archive marked incomplete, before anything is read or written."""
    if getattr(args, "keep_host", False) and (mark := incomplete_mark(comment)):
        print(f"\nImport refused; no files restored: {mark} when it was made, and --keep-host removes what a backup does "
              "not have. Make the backup again (it names each file it could not add), or import without --keep-host")
        sys.exit(1)


def print_left_out(record: bytes, limit: int | None = 10) -> None:
    """Tell the user what :func:`left_out_record` recorded; silent for any other zip comment. ``limit``: files
    named before the list points at the archive; None names them all, for an archive the user will not have."""
    if mark := incomplete_mark(record):
        print(f"\n  {mark} when it was made, so they were not restored.")
        record = record.partition(b"\n")[2]
    header, *stores = record.decode("utf-8", "replace").split("\n")
    if header != _LEFT_OUT_HEADER:
        return
    print(f"\n  {header} ({len(stores)} file(s)):")
    for store in stores[:limit]:
        print(f"    {sanitize_command_for_display(store)}")
    if limit is not None and len(stores) > limit:
        print(f"    ... and {len(stores) - limit} more (full list: unzip -z <archive>)")
    print("  Copy a profile's chats on the source machine with: hermes -p <name> backup --quick")
