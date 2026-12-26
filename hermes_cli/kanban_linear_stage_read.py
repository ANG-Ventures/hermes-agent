"""Linear cold recovery: offline read projection of one staged card for ``show`` (t_03a1a8ec).

OFFLINE. Nothing calls it yet; it is the shared projection a future CLI ``show`` and worker ``kanban_show`` read
from. :func:`read_stage_show` opens ONE named, existing stage file written by
:func:`~hermes_cli.kanban_linear_stage.stage_batch`, read-only (SQLite URI ``mode=ro``, path percent-escaped), in
ONE read transaction, and returns a JSON-compatible dict for one task. It never reads any other file: no operational
board, no sibling store, no fallback. It has no side effects and is a display projection only, NOT an
authorization, ownership or freshness check.

The whole stage is verified before any task lookup, so a damaged stage is never reported as a missing task:

* UTF-8 encoding; exactly the three ``linear_stage_*`` tables with the stage module's own DDL and their implicit
  indexes, nothing else (no extra table, view, trigger or index; an operational ``tasks`` table fails this);
* one batch row, ``id = 1``, ``schema_version == SCHEMA_VERSION``, well-formed scope equal to ``enrollment``,
  ``card_count`` / ``edge_count`` equal to the stored rows, at least one card;
* every card: well-formed ``task_id`` and lowercase issue UUID, unique, ``origin`` native|migrated, ``blocked``,
  unassigned (NULL, not ``''``), ``execution_permitted = 0``, ``title`` text, ``description`` text or NULL;
* every edge: both ends staged cards, not a self edge, a known link kind, integer ``revision >= 1``, integer
  ``present`` 0|1;
* every value has its declared storage type (``typeof``), and every text decodes as strict UTF-8 (no invalid
  bytes, no encoded surrogates). Text is returned byte-exact; NULL stays ``None`` and ``''`` stays ``''``.

Errors: :class:`StageInvalidError` (malformed, damaged or mismatched stage), :class:`StageReadError` (its base: the
file could not be read, e.g. busy), :class:`StageTaskNotFound` (valid stage, no such task; NOT a
``StageReadError``), ``FileNotFoundError`` (no regular file at ``path``), ``TypeError`` (bad argument types).

Result schema (``"schema": "linear-stage-show/1"``)::

    {"schema": str,
     "task": {"id": str, "title": str, "body": str | None, "status": "blocked", "assignee": None},
     "stage": {"issue_id": str, "origin": "native" | "migrated",
               "enrollment": {"enrollment_id": str, "workspace_id": str, "team_id": str}},
     "parents": [task id, ...],                  # sorted, unique, active edges only
     "children": [task id, ...],                 # sorted, unique, active edges only
     "parent_links": [{"id": str, "kind": str}, ...],   # one per active (id, kind), sorted; removed edges excluded
     "child_links": [{"id": str, "kind": str}, ...],
     "unavailable": [field, ...]}                # UNAVAILABLE: operational fields a stage does not hold

A recovery stage also returns ``recovery.record``: the optional details pair ``record_status`` (a known kanban
status) and ``record_priority`` (an int, not a bool), shown as ``{"availability": "recorded", ...}``, or
``"unknown"`` with both values ``None`` when a legacy stage lacks the pair. It is informational provider metadata
only: never ``task.status`` / ``task.priority``, not a freshness claim, never execution or authorization. A partial,
mistyped or unknown pair, or any other extra details key, fails the whole stage as malformed.

A recovered comment from an attributed index entry (t_d94d416c) also carries ``author``, ``created_at`` and
``attribution: {"availability": "recorded", "provenance": "matched-to-checkpoint" | "uncertified", "note"}``:
``matched-to-checkpoint`` only when the recovery checkpoint's digest (which binds both values) matched. Informational,
never authorization. Comments without attribution keep their previous shape (author/time unavailable).

A rebuilt card with a text the send filter refuses (t_21816ec3) also carries ``recovery.withheld_texts``: ``[{"field",
"code"}, ...]``, the names its checkpoint certified; that text is not in the result. When the card's own title or body
is one of them the card is a stub: ``recovery.stub`` true, a fixed title, ``body`` None, ``recovery.waiting_comments``
and ``recovery.waiting_parents`` for what waits behind it, and ``stage.issue_id`` None when Linear has no issue for it.

A card rebuilt from a ``checkpoint_as_of`` checkpoint (t_721ce4c3) also carries ``recovery.checkpoint_as_of``: ``{"at",
"note", "missing": {"card": bool, "comments": int, "links": int}}``, its changes that were not in Linear when the checkpoint was written.

Fields in ``unavailable`` are absent from the result, never defaulted or inferred (no history, placement,
diagnostics, worker context, notifications, approval, home or boomerang state).

Limits: a stage in WAL mode without its ``-shm`` cannot be opened read-only and is reported as a read error; native
task ids are not re-derived from the issue UUID; edge revision history is not re-verified beyond the stored latest
row.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import urllib.parse
from typing import Any, Dict, List, Tuple

from hermes_cli import sqlite_safe_read as _ssr
from hermes_cli.kanban_db import VALID_LINK_KINDS
from hermes_cli.kanban_linear_checkpoint import _CODE, _FIELD, AS_OF, MASKED, PAST_CAP
from hermes_cli.kanban_linear_edges import _TASK_ID_RE
from hermes_cli.kanban_linear_intake import _SCOPE_RE, _UUID_RE, Enrollment
from hermes_cli.kanban_linear_stage import _DDL, _RECOVERY_DDL, SCHEMA_VERSION, STAGED_STATUS
from hermes_cli.kanban_linear_transport import (ATTRIBUTION_AUTHOR, ATTRIBUTION_TIME, CARD_STATUSES, COMMENT_EXACT_V1,
                                                    TransportRefused, attribution_shape, comment_entry)

RESULT_SCHEMA = "linear-stage-show/1"
UNAVAILABLE = tuple(sorted((
    "approval", "attachments", "comments", "diagnostics", "events", "home", "latest_review", "notifications",
    "placement", "runs", "unsatisfied_parents", "worker_context",
    "task.artifact_pointer", "task.boomerang_wake", "task.completed_at", "task.completion_contract",
    "task.created_at", "task.created_by", "task.current_run_id", "task.last_failure_error", "task.model_override",
    "task.priority", "task.provider_override", "task.reasoning_effort", "task.result", "task.started_at",
    "task.tenant", "task.workspace_kind", "task.workspace_path",
)))

# Optional paired recovery-details keys: provider record metadata, display only (t_836ecca6).
_RECORD_PAIR = frozenset({"record_status", "record_priority"})
# t_d94d416c: a comment's recovered author label and created_at, present only for an attributed index entry.
_ATTRIBUTION_KEYS = frozenset({ATTRIBUTION_AUTHOR, ATTRIBUTION_TIME, "attribution"})
_PROVENANCE = {"checkpoint": "matched-to-checkpoint", "uncertified": "uncertified"}
ATTRIBUTION_NOTE = ("informational: the comment's stored author label and created_at as recorded in Linear; not an "
                    "identity check, never authorization to execute or approve work")
RECORD_NOTE = ("informational: provider record metadata captured at recovery; not current, not operational, "
               "not used for execution, scheduling or authorization")

# t_721ce4c3: from a ``checkpoint_as_of`` checkpoint; ``missing``: this card's changes Linear did not have.
AS_OF_NOTE = "what Linear held at this time and what was sent to it since; anything else written on the board later is not here"

_EXPECTED_MASTER = frozenset(
    [("table", ddl.split()[2][len("main."):], ddl.split()[2][len("main."):], ddl.replace("main.", "", 1))
     for ddl in _DDL]
    + [("index", "sqlite_autoindex_linear_stage_cards_1", "linear_stage_cards", None),
       ("index", "sqlite_autoindex_linear_stage_cards_2", "linear_stage_cards", None),
       ("index", "sqlite_autoindex_linear_stage_edges_1", "linear_stage_edges", None)])

_RECOVERY_MASTER = _EXPECTED_MASTER | {
    ("table", "linear_stage_recovery", "linear_stage_recovery", _RECOVERY_DDL[0].replace("main.", "", 1)),
    ("index", "sqlite_autoindex_linear_stage_recovery_1", "linear_stage_recovery", None),
}

# (column, allowed typeof() results)
_BATCH_COLS = (("id", "integer"), ("schema_version", "integer"), ("enrollment_id", "text"),
               ("workspace_id", "text"), ("team_id", "text"), ("card_count", "integer"), ("edge_count", "integer"))
_CARD_COLS = (("task_id", "text"), ("issue_id", "text"), ("origin", "text"), ("title", "text"),
              ("description", "text null"), ("status", "text"), ("assignee", "null"),
              ("execution_permitted", "integer"))
_EDGE_COLS = (("parent_task_id", "text"), ("child_task_id", "text"), ("kind", "text"), ("revision", "integer"),
              ("present", "integer"))


class StageReadError(RuntimeError):
    """The stage file could not be read as a stage."""


class StageInvalidError(StageReadError):
    """The stage is malformed, damaged, or does not belong to the given enrollment."""


class StageTaskNotFound(LookupError):
    """The stage is valid and does not hold the requested task."""


def _text(value: Any, what: str) -> str:
    try:
        return value.decode("utf-8", "strict")   # rejects invalid bytes and encoded surrogates
    except UnicodeDecodeError as exc:
        raise StageInvalidError(f"linear stage read: {what} is not strict UTF-8") from exc


def _rows(conn: sqlite3.Connection, table: str, cols: Tuple[Tuple[str, str], ...]) -> List[Tuple[Any, ...]]:
    select = ", ".join(f"typeof({c}), {c}" for c, _ in cols)
    out = []
    for raw in conn.execute(f"SELECT {select} FROM main.{table}"):
        row = []
        for i, (col, allowed) in enumerate(cols):
            kind, value = raw[2 * i].decode("ascii"), raw[2 * i + 1]
            if kind not in allowed.split():
                raise StageInvalidError(f"linear stage read: {table}.{col} has storage type {kind}")
            row.append(_text(value, f"{table}.{col}") if kind == "text" else value)
        out.append(tuple(row))
    return out


def _read(conn: sqlite3.Connection) -> Tuple[list, list, list, Any]:
    if [r[1] for r in conn.execute("PRAGMA database_list")] != [b"main"]:
        raise StageReadError("linear stage read: connection sees more than the one stage file")
    if conn.execute("PRAGMA main.encoding").fetchone()[0] != b"UTF-8":
        raise StageInvalidError("linear stage read: stage encoding is not UTF-8")
    if [r[0] for r in conn.execute("PRAGMA main.quick_check")] != [b"ok"]:
        raise StageInvalidError("linear stage read: stage file fails quick_check")
    master = set()
    for row in conn.execute("SELECT type, name, tbl_name, sql FROM main.sqlite_master"):
        master.add(tuple(None if v is None else _text(v, "schema") for v in row))
    details = None
    if master == _RECOVERY_MASTER:
        details = _rows(conn, "linear_stage_recovery", (("task_id", "text"), ("details", "text")))
    elif master != _EXPECTED_MASTER:
        raise StageInvalidError("linear stage read: schema is not exactly the expected stage tables")
    return (_rows(conn, "linear_stage_batch", _BATCH_COLS), _rows(conn, "linear_stage_cards", _CARD_COLS),
            _rows(conn, "linear_stage_edges", _EDGE_COLS), details)


def _verify_withheld(d, comments):
    """The optional details keys ``comments_past_cap``, a count, ``checkpoint_as_of``, a time and three counts, ``masked_texts``,
    ``[field, marked lines]`` each, and ``withheld`` (``kanban_linear_checkpoint.Withheld.detail``); ValueError when malformed."""
    as_of = d.get(AS_OF, [0, 0, 0, 0])
    if type(as_of) is not list or len(as_of) != 4 or any(type(n) is not int or n < 0 for n in as_of):
        raise ValueError
    if type(d.get(PAST_CAP, 1)) is not int or d.get(PAST_CAP, 1) < 1:
        raise ValueError
    masked = d.get(MASKED, [["body", 1]])
    if type(masked) is not list or not masked or any(
            type(m) is not list or len(m) != 2 or type(m[0]) is not str or not _FIELD.fullmatch(m[0])
            or type(m[1]) is not int or m[1] < 1 for m in masked):
        raise ValueError
    if "withheld" not in d:
        return
    w = d["withheld"]
    texts, stub = w["texts"], w["stub"]
    if (set(w) - {"issue_absent"} != {"texts", "stub", "comments", "links"} or w.get("issue_absent", True) is not True
            or not texts or any(len(t) != 2 or not _FIELD.fullmatch(t[0]) or not _CODE.fullmatch(t[1]) for t in texts)
            or stub is not any(field in ("title", "body") for field, _ in texts)
            or any(type(c) is not int or c < 1 for c in w["comments"])
            or any(not _TASK_ID_RE.fullmatch(p) for p in w["links"])
            or (not stub and (w["comments"] or w["links"] or "issue_absent" in w))
            or {c["id"] for c in comments} & {*w["comments"], *(int(f.partition(":")[2]) for f, _ in texts if ":" in f)}):
        raise ValueError


def _verify_details(rows, task_ids, active_pairs):
    out, seen_local, seen_remote = {}, set(), set()
    try:
        for tid, raw in rows:
            d = json.loads(raw)
            count, comments = d["unbound_comments"], d["comments"]
            if "record" in d:  # Derived for display only; never a persisted field.
                raise ValueError
            record = _RECORD_PAIR & set(d)
            if record and record != _RECORD_PAIR:   # partial pair
                raise ValueError
            status, priority = d.pop("record_status", None), d.pop("record_priority", None)
            if record and (type(status) is not str or status not in CARD_STATUSES or type(priority) is not int):
                raise ValueError
            d["record"] = ({"availability": "recorded", "status": status, "priority": priority, "note": RECORD_NOTE}
                           if record else
                           {"availability": "unknown", "status": None, "priority": None, "note": RECORD_NOTE})
            _verify_withheld(d, comments)
            fields = set(d) - {"comments", "unbound_comments", "record", "withheld", PAST_CAP, AS_OF, MASKED}
            if fields == {"removed_parents"}:  # cache written by the pair-only reader
                removed = [{"id": p, "kind": None} for p in d.pop("removed_parents")]
                d["removed_links"] = removed
            elif fields == {"removed_links"}:
                removed = d["removed_links"]
            else:
                raise ValueError
            if type(count) is not int or count < 0 or not isinstance(comments, list) or not isinstance(removed, list):
                raise ValueError
            ids = []
            for link in removed:
                parent, kind = link["id"], link["kind"]
                if (set(link) != {"id", "kind"} or not _TASK_ID_RE.fullmatch(parent) or parent == tid
                        or (parent, tid) in active_pairs or (kind is not None and kind not in VALID_LINK_KINDS)):
                    raise ValueError
                ids.append(parent)
            if ids != sorted(set(ids)):
                raise ValueError
            for c in comments:
                cid, remote = c["id"], c["remote_id"]
                attributed = _ATTRIBUTION_KEYS & set(c)
                if attributed and (attributed != _ATTRIBUTION_KEYS or COMMENT_EXACT_V1 not in c
                                   or c["attribution"] not in _PROVENANCE):
                    raise ValueError
                if (set(c) - {COMMENT_EXACT_V1} - _ATTRIBUTION_KEYS != {"id", "remote_id", "body"}
                        or type(cid) is not int or cid < 1 or cid in seen_local
                        or not _UUID_RE.fullmatch(remote) or remote in seen_remote or not isinstance(c["body"], str)):
                    raise ValueError
                c["body"].encode("utf-8", "strict")
                if attributed:
                    try:
                        author, created = attribution_shape(c.pop(ATTRIBUTION_AUTHOR), c.pop(ATTRIBUTION_TIME))
                    except TransportRefused as exc:
                        raise ValueError from exc
                    c["author"], c["created_at"] = author, created
                    c["attribution"] = {"availability": "recorded", "provenance": _PROVENANCE[c["attribution"]],
                                        "note": ATTRIBUTION_NOTE}
                if COMMENT_EXACT_V1 in c:
                    if c.pop(COMMENT_EXACT_V1) != comment_entry(remote, c["body"])[COMMENT_EXACT_V1]:
                        raise ValueError
                    c["body_verification"] = "exact"
                else:
                    c["body_verification"] = "stored_form"  # includes stages made before exact verification
                seen_local.add(cid)
                seen_remote.add(remote)
            out[tid] = d
        if set(out) != task_ids or len(out) != len(rows):
            raise ValueError
    except (ValueError, KeyError, TypeError) as exc:
        raise StageInvalidError("linear stage read: malformed recovery details") from exc
    return out


def _verify(enrollment: Enrollment, batch: list, cards: list, edges: list) -> None:
    if len(batch) != 1:
        raise StageInvalidError(f"linear stage read: expected one batch row, found {len(batch)}")
    bid, version, enr_id, ws_id, team_id, card_count, edge_count = batch[0]
    if bid != 1 or version != SCHEMA_VERSION:
        raise StageInvalidError(f"linear stage read: unsupported batch id/schema_version {bid}/{version}")
    for value in (enr_id, ws_id, team_id):
        if not _SCOPE_RE.fullmatch(value):
            raise StageInvalidError("linear stage read: batch scope field is malformed")
    if (enr_id, ws_id, team_id) != (enrollment.enrollment_id, enrollment.workspace_id, enrollment.team_id):
        raise StageInvalidError("linear stage read: stage enrollment does not match the requested enrollment")
    if card_count != len(cards) or edge_count != len(edges) or not cards:
        raise StageInvalidError(f"linear stage read: declared counts {card_count}/{edge_count} do not match "
                                f"stored {len(cards)}/{len(edges)} (or empty)")
    ids, issues = set(), set()
    for task_id, issue_id, origin, _title, _desc, status, assignee, execution in cards:
        if not _TASK_ID_RE.fullmatch(task_id) or not _UUID_RE.fullmatch(issue_id):
            raise StageInvalidError("linear stage read: card task id or issue id is malformed")
        if task_id in ids or issue_id in issues:
            raise StageInvalidError("linear stage read: duplicate card task id or issue id")
        ids.add(task_id)
        issues.add(issue_id)
        if origin not in ("native", "migrated"):
            raise StageInvalidError(f"linear stage read: card {task_id} has unknown origin")
        if status != STAGED_STATUS or assignee is not None or execution != 0:
            raise StageInvalidError(f"linear stage read: card {task_id} is not blocked, unassigned, non-executable")
    seen = set()
    for parent, child, kind, revision, present in edges:
        if parent not in ids or child not in ids:
            raise StageInvalidError("linear stage read: edge endpoint is not a staged card")
        if parent == child:
            raise StageInvalidError("linear stage read: self edge")
        if kind not in VALID_LINK_KINDS:
            raise StageInvalidError(f"linear stage read: unknown link kind {kind!r}")
        if revision < 1 or present not in (0, 1):
            raise StageInvalidError("linear stage read: edge revision or present flag out of range")
        if (parent, child, kind) in seen:
            raise StageInvalidError("linear stage read: duplicate edge")
        seen.add((parent, child, kind))


def read_stage_show(path: Any, enrollment: Enrollment, task_id: str, *, recovery: bool = False) -> Dict[str, Any]:
    """Return the show projection of ``task_id`` from the stage file at ``path``; see the module docstring."""
    if not isinstance(enrollment, Enrollment):
        raise TypeError("linear stage read: enrollment must be an Enrollment")
    if type(task_id) is not str:
        raise TypeError("linear stage read: task_id must be a str")
    fs_path = os.fspath(path)
    if not isinstance(fs_path, str):
        raise TypeError("linear stage read: path must be a str or os.PathLike[str]")
    if not os.path.isfile(fs_path):       # the kernel resolves the name the caller gave; dangling links fail here
        raise FileNotFoundError(f"linear stage read: no stage file at {fs_path}")
    try:
        fs_path = os.path.realpath(fs_path, strict=True)   # symlinks before '..'; every component must exist
    except OSError as exc:
        raise FileNotFoundError(f"linear stage read: no stage file at {fs_path}") from exc
    uri = "file:" + urllib.parse.quote(fs_path) + "?mode=ro"

    try:
        conn = _ssr.connect_tracked(uri, tracking_path=fs_path, uri=True, isolation_level=None)
    except sqlite3.Error as exc:
        raise StageReadError(f"linear stage read: could not open stage read-only ({exc})") from exc
    try:
        conn.text_factory = bytes
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")
        try:
            batch, cards, edges, rows = _read(conn)   # one read snapshot
        finally:
            conn.execute("COMMIT")
    except sqlite3.Error as exc:
        if getattr(exc, "sqlite_errorname", "") in ("SQLITE_NOTADB", "SQLITE_CORRUPT"):
            raise StageInvalidError(f"linear stage read: not a valid stage file ({exc})") from exc
        raise StageReadError(f"linear stage read: could not read stage ({exc})") from exc
    finally:
        conn.close()

    _verify(enrollment, batch, cards, edges)
    if recovery and rows is None:
        raise StageInvalidError("linear stage read: recovery details missing")
    active = [(p, c, k) for p, c, k, _rev, present in edges if present == 1]
    details = _verify_details(rows, {c[0] for c in cards}, {(p, c) for p, c, _ in active}) if rows is not None else None
    card = next((c for c in cards if c[0] == task_id), None)
    if card is None:
        raise StageTaskNotFound(f"linear stage read: task {task_id!r} is not in this stage")
    _, issue_id, origin, title, description, status, _assignee, _execution = card
    removed = details[task_id]["removed_links"] if details is not None else []
    parent_links = sorted((p, k) for p, c, k in active if c == task_id)
    child_links = sorted((c, k) for p, c, k in active if p == task_id)
    recovery_view = {}
    if details is not None:
        comments = details[task_id]["comments"]
        unbound = details[task_id]["unbound_comments"]
        exact = sum(c["body_verification"] == "exact" for c in comments)
        legacy = len(comments) - exact
        coverage = ("mixed" if exact and (legacy or unbound) else "exact" if exact else
                    "legacy" if legacy else "unbound" if unbound else "none")
        recorded = [c["attribution"]["provenance"] for c in comments if "attribution" in c]
        who = ("author/time unavailable" if not recorded else
               f"author/time recorded for {len(recorded)} "
               f"({sum(p == 'matched-to-checkpoint' for p in recorded)} matched-to-checkpoint, "
               f"{sum(p == 'uncertified' for p in recorded)} uncertified), "
               f"unavailable for {len(comments) - len(recorded)}; informational only")
        recovery_view = {"comments": comments, "recovery": {
            "completeness": "unknown", "comment_coverage": coverage,
            "comment_text": f"{exact} exact projected UTF-8, {legacy} stored form only; {who}",
            "card_body": "source projection; origin header and original nullness unavailable",
            "unbound_comments": unbound,
            "removed_parents": [link["id"] for link in removed], "removed_links": removed,
            "removed_link_kind": ("unavailable" if all(link["kind"] is None for link in removed) else
                                  "partial" if any(link["kind"] is None for link in removed) else "exact"),
            "record": details[task_id]["record"],
        }}
        if PAST_CAP in details[task_id]:
            recovery_view["recovery"][PAST_CAP] = details[task_id][PAST_CAP]
        if MASKED in details[task_id]:
            recovery_view["recovery"][MASKED] = [{"field": f, "lines": n} for f, n in details[task_id][MASKED]]
        if AS_OF in details[task_id]:
            at, own, waiting, links = details[task_id][AS_OF]
            recovery_view["recovery"][AS_OF] = {
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)), "note": AS_OF_NOTE,
                "missing": {"card": bool(own), "comments": waiting, "links": links}}
        held = details[task_id].get("withheld")
        if held:
            more = recovery_view["recovery"]
            more["withheld_texts"] = [{"field": field, "code": code} for field, code in held["texts"]]
            if held["stub"]:
                more.update(stub=True, waiting_comments=held["comments"], waiting_parents=held["links"],
                            card_body="withheld: this is a stub, not the card's title and body")
                issue_id = None if held.get("issue_absent") else issue_id
    return {
        "schema": RESULT_SCHEMA,
        "task": {"id": task_id, "title": title, "body": description, "status": status, "assignee": None},
        "stage": {"issue_id": issue_id, "origin": origin,
                  "enrollment": {"enrollment_id": batch[0][2], "workspace_id": batch[0][3],
                                 "team_id": batch[0][4]}},
        "parents": sorted({p for p, _ in parent_links}),
        "children": sorted({c for c, _ in child_links}),
        "parent_links": [{"id": p, "kind": k} for p, k in parent_links],
        "child_links": [{"id": c, "kind": k} for c, k in child_links],
        "unavailable": [x for x in UNAVAILABLE if details is None or x != "comments"],
        **recovery_view,
    }
