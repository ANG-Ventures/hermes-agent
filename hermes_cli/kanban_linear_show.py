"""Linear cold recovery: the ONE staged ``show`` projection behind CLI ``show`` and worker ``kanban_show`` (t_97c5d175).

Built-in recovery readers resolve a fixed sidecar from the selected Linear board. A trusted in-process caller may
also pass a :class:`StageShowReader` directly; no CLI flag or tool argument accepts an arbitrary stage path.
Ordinary shows prefer operational rows; stages never provide execution state.

With a reader the handler returns from here BEFORE it opens an operational board, the archive, notify subscriptions,
diagnostics, the run context or placement: the only file read is the stage, read-only, by
:func:`~hermes_cli.kanban_linear_stage_read.read_stage_show`. Its result is the projection, unchanged: ``null`` and
``""`` stay distinct, text is byte-exact (CRLF, Unicode, whitespace), ids are deduped, both typed link lists and the
explicit ``unavailable`` list are kept. Nothing absent is defaulted or inferred. A missing or invalid stage, or a task
the stage does not hold, is refused; there is never a fallback to a board and no id is minted.

Show options the stage cannot honour (``--board``, ``--state-type`` / ``--state-name``, a tool ``board``) are refused
by name, never ignored. Plain text labels the card STAGED and blocked, marks empty apart from null and from
unavailable, quotes text values, and prints control, format and separator characters (ESC, CR, bidi overrides, ...)
as visible escapes so stage text cannot drive the terminal.
"""
from __future__ import annotations

import argparse
import json
import os
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, List

from hermes_cli.kanban_linear_checkpoint import AS_OF, MASKED, PAST_CAP
from hermes_cli.kanban_linear_intake import Enrollment
from hermes_cli.kanban_linear_stage_read import StageReadError, StageTaskNotFound, read_stage_show
from hermes_cli.kanban_output import _err, _print_json


@dataclass(frozen=True)
class StageShowReader:
    """A caller-built binding of one stage file to one enrollment. Built in-process by trusted code only."""

    path: str
    enrollment: Enrollment
    recovery: bool = False

    def __post_init__(self) -> None:
        path = os.fspath(self.path)
        if not isinstance(path, str):
            raise TypeError("linear stage show: path must be a str or os.PathLike[str]")
        if not isinstance(self.enrollment, Enrollment):
            raise TypeError("linear stage show: enrollment must be an Enrollment")
        object.__setattr__(self, "path", path)


class StagedShowRefused(ValueError):
    """The staged show was refused (unsupported option, unreadable stage, task not in the stage)."""


def staged_view(reader: StageShowReader, task_id: str) -> Dict[str, Any]:
    """The shared projection: the stage reader's result for ``task_id``, or :class:`StagedShowRefused`."""
    if not isinstance(reader, StageShowReader):
        raise TypeError("linear stage show: stage_reader must be a StageShowReader")
    try:
        return read_stage_show(reader.path, reader.enrollment, task_id, recovery=reader.recovery)
    except StageTaskNotFound as exc:
        raise StagedShowRefused(f"no such task in the stage: {task_id} ({exc}); nothing else was read") from exc
    except (StageReadError, FileNotFoundError) as exc:
        raise StagedShowRefused(f"stage unreadable, refused with no fallback: {exc}") from exc


def _refuse_options(pairs) -> None:
    named = sorted({flag for flag, value in pairs if value is not None})
    if named:
        raise StagedShowRefused(f"not supported for a staged card (a stage is not a board and holds no runs): "
                                f"{', '.join(named)}; nothing was read")


# --- plain text -------------------------------------------------------------------------------------------------

_ESCAPE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
_NAMED = {"\\": "\\\\", '"': '\\"', "\r": "\\r", "\n": "\\n", "\t": "\\t"}


def _safe(text: str) -> str:
    """``text`` with backslash, quote and every control/format/separator character as a visible escape."""
    out = []
    for ch in text:
        if ch in _NAMED:
            out.append(_NAMED[ch])
        elif unicodedata.category(ch) in _ESCAPE_CATEGORIES:
            cp = ord(ch)
            out.append(f"\\x{cp:02x}" if cp < 0x100 else f"\\u{cp:04x}" if cp < 0x10000 else f"\\U{cp:08x}")
        else:
            out.append(ch)
    return "".join(out)


def _quoted(text: str) -> str:
    return f'"{_safe(text)}"' + ("  (empty)" if text == "" else "")


def _links(links: List[Dict[str, str]]) -> str:
    return ", ".join(f"{link['id']} ({link['kind']})" for link in links) or "(none)"


def format_text(view: Dict[str, Any]) -> str:
    task, stage = view["task"], view["stage"]
    enr = stage["enrollment"]
    lines = [
        f"Task {task['id']} [STAGED, blocked]: {_quoted(task['title'])}",
        "  source:    linear stage (offline read-only projection; not an operational board)",
        f"  schema:    {view['schema']}",
        f"  status:    {task['status']} (staged)",
        "  assignee:  (none: unassigned)" if task["assignee"] is None else f"  assignee:  {_quoted(task['assignee'])}",
        f"  issue:     {stage['issue_id'] or '(none in Linear)'}",
        f"  origin:    {stage['origin']}",
        f"  enrollment: {_safe(enr['enrollment_id'])} / {_safe(enr['workspace_id'])} / {_safe(enr['team_id'])}",
        f"  parents:   {_links(view['parent_links'])}",
        f"  children:  {_links(view['child_links'])}",
        "",
    ]
    body, rec = task["body"], view.get("recovery", {})
    if rec.get("stub"):
        lines.append("Body: (withheld)")
    elif body is None:
        lines.append("Body: (null: the issue has no description)")
    elif body == "":
        lines.append('Body: ""  (empty)')
    else:
        parts = body.split("\n")
        lines.append(f"Body ({len(parts)} line{'s' if len(parts) != 1 else ''}, escaped; '|' starts each line):")
        lines.extend(f"  |{_safe(part)}" for part in parts)
    if rec:
        lines += ["", "Recovery completeness: unknown", "  Body: " + rec["card_body"],
                  f"  Comments [{rec['comment_coverage']}]: {rec['comment_text']} "
                  f"({rec['unbound_comments']} unbound, not imported)"]
        lines.extend(f"    {c['id']} ({c['remote_id']}, {c['body_verification']}"
                     + (f"; by {_quoted(c['author'])} at {c['created_at']}, {c['attribution']['provenance']}"
                        if "attribution" in c else "") + f"): {_quoted(c['body'])}"
                     for c in view["comments"])
        removed = [{"id": link["id"], "kind": link["kind"] or "kind unavailable"} for link in rec["removed_links"]]
        lines.append("  Removed parents: " + _links(removed))
        if AS_OF in rec:
            gone = rec[AS_OF]["missing"]
            what = ["the card's own title, text, status or priority"] * gone["card"] + [
                f"{gone[k]} {k}" for k in ("comments", "links") if gone[k]]
            lines.append(f"  As of {rec[AS_OF]['at']}: {rec[AS_OF]['note']}")
            lines.append("  Newer already then, not recovered: " + (", ".join(what) or "(nothing on this card)"))
        if PAST_CAP in rec:
            lines.append(f"  Newer comments past the per-card cap, never sent to Linear, not recovered: {rec[PAST_CAP]}")
        if "withheld_texts" in rec:
            lines.append("  Withheld (refused by the send filter, not recovered): "
                         + ", ".join(f"{t['field']} ({t['code']})" for t in rec["withheld_texts"]))
        if MASKED in rec:
            lines.append("  Marked lines (their end was withheld by the send filter, not recovered): "
                         + ", ".join(f"{t['field']} ({t['lines']})" for t in rec[MASKED]))
        if rec.get("stub"):
            lines.append("  Waiting behind this card, not recovered: comments "
                         + (", ".join(map(str, rec["waiting_comments"])) or "(none)")
                         + "; links from " + (", ".join(rec["waiting_parents"]) or "(none)"))
    lines += ["", "Unavailable (not held by a stage; not shown, not inferred):",
              "  " + ", ".join(view["unavailable"])]
    return "\n".join(lines)


# --- handler entry points ---------------------------------------------------------------------------------------

def cli_show(args: argparse.Namespace, reader: StageShowReader) -> int:
    """``hermes kanban show`` with an injected stage reader. rc 2 = refused option, rc 1 = refused read."""
    try:
        _refuse_options((("--board", getattr(args, "board", None)), ("--board", getattr(args, "verb_board", None)),
                         ("--state-type", getattr(args, "state_type", None)),
                         ("--state-name", getattr(args, "state_name", None))))
    except StagedShowRefused as exc:
        return _err(f"kanban show: {exc}", 2)
    try:
        view = staged_view(reader, args.task_id)
    except StagedShowRefused as exc:
        return _err(f"kanban show: {exc}")
    if getattr(args, "json", False):
        _print_json(view, ascii=True)   # lossless JSON; no raw bidi/format character reaches the terminal
    else:
        print(format_text(view))
    return 0


def worker_show(args: dict, task_id: str, reader: StageShowReader) -> str:
    """``kanban_show`` with an injected stage reader: the projection as JSON, or :class:`StagedShowRefused`."""
    _refuse_options((("board", args.get("board")),))
    return json.dumps(staged_view(reader, task_id), ensure_ascii=False)
