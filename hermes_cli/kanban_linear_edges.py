"""Linear cold recovery: project typed edges and exact removals onto local task ids (t_f03409d9).

Pure function, no DB, no provider. Inputs are already verified upstream:

* ``issue_map``: the COMPLETE scoped map ``canonical issue UUID -> task id`` (native or legacy ids alike).
* ``records``: unordered relation records for the enrolled scope. Each names a directed typed triple
  ``(parent issue, child issue, kind)``, a positive integer ``revision`` for that triple and an explicit
  ``present`` boolean. The history of every triple is complete from revision 1.

Output: the sorted active ``(parent task, child task, kind)`` tuples and the latest revision per triple,
removals included. A triple absent from ``records`` is simply unknown here: omitted history is never read
as a deletion, and nothing here claims the remote history is complete. Any malformed, foreign, gapped,
conflicting, dangling or self record refuses the whole projection; inputs are never mutated.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, Iterable, Tuple

from hermes_cli.kanban_db import VALID_LINK_KINDS
from hermes_cli.kanban_linear_intake import _SCOPE_RE, _UUID_RE, Enrollment

_TASK_ID_RE = re.compile(r"t_[0-9a-f]{4,64}")


class EdgeInputError(ValueError):
    """The map or a record is malformed, foreign, gapped, conflicting, dangling or a self edge."""


@dataclass(frozen=True)
class RelationRecord:
    workspace_id: str
    team_id: str
    parent_issue_id: str
    child_issue_id: str
    kind: str
    revision: int
    present: bool


@dataclass(frozen=True)
class EdgeProjection:
    active: Tuple[Tuple[str, str, str], ...]               # (parent task, child task, kind), sorted
    latest: Tuple[Tuple[str, str, str, int, bool], ...]    # (parent, child, kind, revision, present), sorted


def _check_map(issue_map: object) -> Dict[str, str]:
    if type(issue_map) is not dict:
        raise EdgeInputError("linear edges: issue map must be a dict[str, str]")
    seen: Dict[str, str] = {}
    for issue_id, task_id in issue_map.items():
        if not isinstance(issue_id, str) or not _UUID_RE.fullmatch(issue_id):
            raise EdgeInputError("linear edges: map key is not a canonical lowercase issue UUID")
        if not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id):
            raise EdgeInputError("linear edges: map target is not a task id")
        if task_id in seen:
            raise EdgeInputError(f"linear edges: two issues map to task {task_id}")
        seen[task_id] = issue_id
    return dict(issue_map)


def project_edges(enrollment: Enrollment, issue_map: Dict[str, str],
                  records: Iterable[RelationRecord]) -> EdgeProjection:
    for name in ("enrollment_id", "workspace_id", "team_id"):
        value = getattr(enrollment, name, None)
        if not isinstance(value, str) or not _SCOPE_RE.fullmatch(value):
            raise EdgeInputError(f"linear edges: enrollment {name} is missing or malformed")
    ids = _check_map(issue_map)

    history: Dict[Tuple[str, str, str], Dict[int, bool]] = {}
    for r in list(records):
        if type(r) is not RelationRecord:
            raise EdgeInputError("linear edges: record is not a RelationRecord")
        if r.workspace_id != enrollment.workspace_id or r.team_id != enrollment.team_id:
            raise EdgeInputError("linear edges: record is outside the enrolled scope")
        for end in (r.parent_issue_id, r.child_issue_id):
            if not isinstance(end, str) or not _UUID_RE.fullmatch(end):
                raise EdgeInputError("linear edges: record end is not a canonical lowercase issue UUID")
            if end not in ids:
                raise EdgeInputError(f"linear edges: dangling edge, issue {end} has no task")
        if r.parent_issue_id == r.child_issue_id:
            raise EdgeInputError("linear edges: self edge")
        if not isinstance(r.kind, str) or r.kind not in VALID_LINK_KINDS:
            raise EdgeInputError(f"linear edges: unknown kind {r.kind!r}")
        if type(r.revision) is not int or r.revision < 1:
            raise EdgeInputError("linear edges: revision must be a positive int (bool refused)")
        if type(r.present) is not bool:
            raise EdgeInputError("linear edges: present must be a bool")
        revs = history.setdefault((r.parent_issue_id, r.child_issue_id, r.kind), {})
        if revs.get(r.revision, r.present) != r.present:
            raise EdgeInputError(f"linear edges: conflicting records at revision {r.revision}")
        revs[r.revision] = r.present   # exact redelivery collapses here

    latest = []
    for (parent, child, kind), revs in history.items():
        top = max(revs)
        if len(revs) != top:
            raise EdgeInputError(f"linear edges: revision gap in {parent}->{child} {kind}")
        latest.append((ids[parent], ids[child], kind, top, revs[top]))
    latest.sort()
    return EdgeProjection(active=tuple((p, c, k) for p, c, k, _, present in latest if present),
                          latest=tuple(latest))
