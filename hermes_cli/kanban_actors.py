"""Comment attribution (D2 C2). Registry format and answers mirror hermes-home scripts/lib/actors.py.

Resolution describes a claim, not authority. Only the existing kernel checks supply proof.
Run python -m hermes_cli.kanban_actors [--apply] on the selected board for open-card backfill.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing, nullcontext
import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import NamedTuple, Optional

from hermes_constants import named_profile_is_live
from hermes_cli import kanban_records as records, kanban_records_schema as schema, record_switch

_log = logging.getLogger(__name__)

SCHEMA = 1
KINDS = ("person", "operator_agent", "worker", "automation", "external", "unknown")
PROOFS = ("token", "gateway", "run", "cron", "grant", "none")
RULING_PROOFS = ("token", "gateway", "grant")
LISTED_KINDS = ("person", "operator_agent", "automation")   # the other kinds are derived, never listed
FIELDS = frozenset({"id", "kind", "operator", "spawnable", "aliases", "assignee_label"})


@dataclass(frozen=True)
class Actor:
    id: str
    kind: str
    operator: bool
    spawnable: bool
    assignee_label: Optional[str]   # what tasks.assignee holds for this actor; None = no card is assigned to it


class RegistryError(ValueError):
    """config/actors.json is missing, unreadable or malformed."""


class Registry(NamedTuple):
    by_label: dict             # id or alias -> Actor
    external_prefixes: tuple


def _index(rows, prefixes=()) -> Registry:
    """[(Actor, aliases)] -> Registry; RegistryError when two rows claim one label."""
    by = {}
    for actor, aliases in rows:
        for label in (actor.id, *aliases):
            if label in by:
                raise RegistryError(f"label {label!r} is claimed twice ({by[label].id}, {actor.id})")
            by[label] = actor
    for actor, _ in rows:
        if actor.assignee_label is not None and by.get(actor.assignee_label) is not actor:
            raise RegistryError(f"{actor.id}: assignee_label {actor.assignee_label!r} is not one of its own labels")
    return Registry(by, tuple(prefixes))


FALLBACK = _index([
    (Actor("ace", "person", True, False, "human:ace"), ("human:ace",)),
    (Actor("apollo", "operator_agent", True, False, "human:apollo"),
     ("default", "human:apollo", "user", "apollo/operator")),
    (Actor("aegis", "operator_agent", True, False, "human:aegis"), ("human:aegis", "aegis/operator")),
])

_GRANT = re.compile(r"\[grant:[^\]]*\]\s*")
_UNVERIFIED = "unverified:"
_SUBAGENT = "(subagent)"
# hermes_cli.kanban.WEB_CHAT_ENV: a CLI child of a browser request. A literal, so that a board write never imports the
# CLI under the lock; a test pins them equal.
WEB_CHAT_ENV = "HERMES_KANBAN_WEB_CHAT"

_KEEP_S = 60.0
_KEPT: dict = {}   # (pid, question...) -> (answer, monotonic time it holds until)


def _split(label) -> tuple:
    """-> (bare lower-case label, whether the kernel's decorations leave its authority standing)."""
    s = label.strip().lower() if isinstance(label, str) else ""
    grant = _GRANT.match(s)
    if grant:
        s = s[grant.end():]
    unverified = s.startswith(_UNVERIFIED)
    if unverified:
        s = s[len(_UNVERIFIED):].strip()
    child = s.endswith(_SUBAGENT)
    if child:
        s = s[:-len(_SUBAGENT)].strip()
    return s, not unverified and (bool(grant) or not child)


def is_label(x) -> bool:
    """A lower-case label as the registry lists it: no ``unverified:``, ``[grant:...]`` or ``(subagent)``."""
    return isinstance(x, str) and bool(x) and _split(x) == (x, True)


def _row(row) -> tuple:
    if not isinstance(row, dict) or set(row) != FIELDS:
        raise RegistryError("a row needs exactly the fields {}: {!r}".format(", ".join(sorted(FIELDS)), row))
    aid, kind, aliases = row["id"], row["kind"], row["aliases"]
    if not isinstance(aliases, list) or not all(is_label(x) for x in [aid, *aliases]):
        raise RegistryError(f"{aid!r}: id and aliases must be lower-case labels with no kernel decoration")
    if kind not in LISTED_KINDS:
        raise RegistryError("{}: kind {!r} is not one of {} (a worker is an installed profile)".format(aid, kind, ", ".join(LISTED_KINDS)))
    if type(row["operator"]) is not bool or type(row["spawnable"]) is not bool:
        raise RegistryError(f"{aid}: operator and spawnable must be true or false")
    if kind == "automation" and row["operator"]:
        raise RegistryError(f"{aid}: automation can not be an operator")
    if kind != "operator_agent" and row["spawnable"]:
        raise RegistryError(f"{aid}: a {kind} can not be spawnable")
    if row["assignee_label"] is not None and not is_label(row["assignee_label"]):
        raise RegistryError(f"{aid}: assignee_label must be a label or null")
    return Actor(aid, kind, row["operator"], row["spawnable"], row["assignee_label"]), aliases


def load(path) -> Registry:
    """The registry file, fully checked; RegistryError on any fault (one bad row voids the file)."""
    try:
        with open(path, encoding="utf-8-sig") as fh:
            doc = json.load(fh)
    except (OSError, ValueError, RecursionError) as e:   # RecursionError: JSON nested too deep
        raise RegistryError(f"cannot read the actor registry: {e}") from e
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        raise RegistryError(f"schema must be {SCHEMA}")
    rows, prefixes = doc.get("actors"), doc.get("external_prefixes")
    if not isinstance(rows, list) or not rows:
        raise RegistryError("actors must be a non-empty list")
    if not isinstance(prefixes, list) or not all(is_label(p) and p.endswith(":") for p in prefixes):
        raise RegistryError("external_prefixes must be a list of lower-case prefixes ending in ':'")
    return _index([_row(r) for r in rows], prefixes)


@lru_cache(maxsize=4)
def _cached(path, stamp) -> Optional[Registry]:
    """One parse per version of the file, also of a malformed one (None). A file that could not be opened is asked
    again: that can pass without the file changing."""
    try:
        return load(path)
    except RegistryError as exc:
        if isinstance(exc.__cause__, OSError):
            raise
        _log.warning("actor registry %s is not usable, only the operators are known: %s", path, exc)
        return None


def current_registry(root=None) -> Registry:
    """The board owner's registry, parsed once per version of the file; RegistryError when there is no usable one."""
    from hermes_cli.kanban_db import kanban_home

    path = (root or kanban_home()) / "config" / "actors.json"
    try:
        st = path.stat()
    except OSError as e:
        raise RegistryError(f"cannot read the actor registry: {e}") from e
    registry = _cached(path, (st.st_mtime_ns, st.st_size, st.st_ino))
    if registry is None:
        raise RegistryError(f"the actor registry {path} is malformed")
    return registry


def resolve(label) -> Actor:
    from hermes_cli.kanban_db import kanban_home

    root = kanban_home()
    try:
        registry = current_registry(root)
    except RegistryError:
        registry = None
    bare, authority = _split(label)
    actor = registry.by_label.get(bare) if registry else None
    if actor is None:
        # A registry that leaves an operator's row out does not take the operator's authority away: every card would
        # strand. A row that is there decides for all its labels, also those it does not list.
        known = FALLBACK.by_label.get(bare)
        actor = known if known and (registry is None or known.id not in registry.by_label) else None
    if actor is not None:
        return actor if authority else replace(actor, operator=False)
    if registry is not None:
        if any(bare.startswith(p) and bare != p for p in registry.external_prefixes):
            return Actor(bare, "external", False, False, None)
        # The length of a profile name. Python 3.11 raises on a path component that is too long; 3.14 answers False.
        if re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", bare) and named_profile_is_live(root / "profiles" / bare):
            return Actor(bare, "worker", False, True, bare)
    return Actor(bare, "unknown", False, False, None)


def may_rule(actor: Actor, proof: str) -> bool:
    """True when a comment by `actor` with this actor_proof may be read as a ruling."""
    return actor.operator and proof in RULING_PROOFS


def _kept(question, look, seconds):
    key = (os.getpid(), *question)
    answer, until = _KEPT.get(key, (None, 0.0))
    if time.monotonic() >= until:
        answer = look()
        _KEPT[key] = answer, time.monotonic() + seconds(answer)
    return answer


def _worker_ancestor():
    """Each look walks the process tree and opens every board. Kept only for a comment written inside a transaction its
    caller opened: :func:`look_ahead` cannot ask before that lock. 60 s stands there: nearly all are the kernel's own
    notes, and a late answer only names a proof this process held within the minute. Who is under a worker stays so.
    "No worker" is asked again: a worker can write before the dispatcher has recorded its pid."""
    from hermes_cli import kanban_identity as ident

    return _kept(("worker",), ident.worker_ancestor_profile, lambda profile: math.inf if profile else _KEEP_S)


def _under_gateway(author):
    """Only a yes is kept, and not for long: a gateway that is still starting has no pid record yet, and a child
    can outlive its gateway."""
    from hermes_cli import kanban_identity as ident

    return _kept(("gateway", author), lambda: ident._runs_under_operator_gateway(author),
                 lambda yes: _KEEP_S if yes else 0.0)


def _asks_worker(author, actor=None):
    """Whether the stamp needs the look for a worker above this process, which opens every board. With the switch off
    only for a label that can rule: of any other, no reader takes a 'run' without a run id for more than a 'none'."""
    from hermes_cli import kanban_identity as ident

    return (record_switch.mode("actors") != "off" or ident.is_operator_label(author)
            or (actor or resolve(author)).operator)


class Ahead(NamedTuple):
    """What :func:`look_ahead` found out before the write lock."""
    worker: Optional[str]
    gateway: bool   # False also when a good token made the question needless: a token gone since then proves nothing
    author: str     # whom ``gateway`` was asked about


def look_ahead(conn, task_id, author, *, run_id=None, session_ref=None) -> Optional[Ahead]:
    """Ask who this process runs under BEFORE the write lock, for the comment about to be written. Always a fresh look.
    None when the stamp will not ask, or when the caller already holds the lock."""
    from hermes_cli import kanban_db as kb, kanban_identity as ident

    label = author.strip().lower()
    operator_label = ident.is_operator_label(label)
    if conn.in_transaction or label.endswith(_SUBAGENT):
        return None
    try:
        if (run_id is not None and kb.review_claim_run_for_session(conn, task_id, session_ref) != run_id
                or _typed_in_chat() or not _asks_worker(author)):
            return None
        worker = ident.worker_ancestor_profile()
        asks_gateway = operator_label and not worker and kb._operator_token_state() != "ok"
        return Ahead(worker, asks_gateway and ident._runs_under_operator_gateway(author.strip()), author.strip())
    except Exception as exc:  # health: allow BLE001 -- the stamp asks again, and decides there what a failure costs
        records.failed("actors", exc)
        return None


def _typed_in_chat():
    """A person typed this command in a gateway chat or the browser. The process that runs it holds the operator's
    proof, not the sender; the chat's admin list says who may run a verb, not who is the operator."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_slash_surface import slash_surface

    if (os.environ.get(WEB_CHAT_ENV) or "").strip() not in ("", "0"):
        return True
    return kb.HAND_TYPED_SLASH.get() and (kb.asked_from_gateway() or slash_surface() is not None)


def chat_comment_note() -> str:
    """What ``comment`` adds to its reply when a person typed it in a chat: such a comment proves no sender."""
    if not _typed_in_chat():
        return ""
    return ("\nThis does not count as a ruling: the board cannot tell who typed it in a chat. To rule on the card, "
            "tell the agent, or run `hermes kanban comment` in a terminal with the operator token.")


def _proof(author, actor, run_id, grant_id, cron_job, ahead=None):
    from hermes_cli import kanban_db as kb, kanban_identity as ident

    if cron_job:
        return "cron"
    if grant_id:
        return "grant"
    if author.lower().endswith(_SUBAGENT):
        return "run" if run_id else "none"
    if run_id is not None or (ahead.worker if ahead else _asks_worker(author, actor) and _worker_ancestor()):
        return "run"
    if author.lower().startswith(_UNVERIFIED) or _GRANT.match(author.lower()):
        return "none"
    # Same two checks as operator_label_proven, kept separate so token rotation
    # cannot relabel a token as gateway. The token is read every time. The CLI accepts a token for any alias;
    # only the kernel's operator labels qualify for gateway ancestry.
    operator_label = ident.is_operator_label(author)
    if (operator_label or actor.operator) and kb._operator_token_state() == "ok":
        return "token"
    if operator_label and (ahead.gateway if ahead else _under_gateway(author)):
        return "gateway"
    return "none"


def _fields(author, actor, proof):
    return actor.id, actor.kind, proof, int(author.strip().lower().endswith(_SUBAGENT))


_UPDATE = "UPDATE task_comments SET actor_id=?, actor_kind=?, actor_proof=?, via_child=? WHERE id=?"


def _session_claimed(conn, task_id, run_id):
    """A session claimed this run for review (``claim --review``, a send-back): no worker was started for it."""
    from hermes_cli import kanban_db as kb

    row = kb._latest_event(conn, task_id, "claimed", run_id)
    claim = kb._json_dict(row[0]) if row else {}
    return claim.get("source_status") == "review" and bool(claim.get("operator_claim") or claim.get("session_ref"))


def _send_back_proof(conn, task_id, author, actor, run_id, held_run, session_ref):
    """-> (the run that proves the author of ``request_changes``' coverage comment, explicit proof or None).

    The comment is always linked to the review run it closes. That run is the author's own only when the caller holds
    it (``held_run``) and a worker had it; held with neither a worker nor a session on record, it proves nothing.
    A caller that names neither a run nor a session (the dashboard route, whose author is a display name) has not
    been identified, so an operator label from it proves nothing."""
    from hermes_cli import kanban_identity as ident

    if held_run is not None and not _session_claimed(conn, task_id, run_id):
        return run_id, None if _worker_had(conn, task_id, run_id) else "none"
    if held_run is not None or session_ref:
        return None, None
    if actor.kind in ("person", "operator_agent") or ident.is_operator_label(_split(author)[0]):
        return None, "none"
    return run_id, None


def stamp_comment(conn, comment_id, *, author, run_id=None, grant_id=None, cron_job=None, proof=None,
                  task_id=None, session_ref=None, send_back=False, held_run=None, ahead=None):
    """Stamp this INSERT, including savepoint probes, whatever ``records.actors`` says and also while it cannot be
    read: the switch is for the readers. So no stamp means a comment from before this rule, and one written during a
    rollback or a config outage carries what was proven then (:func:`_asks_worker`: what costs a look at every board is
    asked there only of a label that can rule). Replay passes an explicit 'none'.

    These are fields of the inserted row itself, not a side table: deferring a shadow
    write past commit would expose unstamped comments and outlive a rolled-back probe.
    """
    try:
        schema.note_stamping(conn, comment_id)
        actor = resolve(author)
        # The CLI also associates human comments with a claimed review run.
        # Keep that link on the row without mistaking it for a worker.
        if send_back:
            run_id, proof = _send_back_proof(conn, task_id, author, actor, run_id, held_run, session_ref)
        elif run_id and task_id and session_ref:
            from hermes_cli import kanban_db as kb
            if kb.review_claim_run_for_session(conn, task_id, session_ref) == run_id:
                run_id = None
        if proof is None and _typed_in_chat():
            proof = "none"
        fields = _fields(author, actor, proof or _proof(author, actor, run_id, grant_id, cron_job, ahead))
        conn.execute(_UPDATE, (*fields, comment_id))
    except Exception as exc:
        if record_switch.mode("actors") == "on" or not conn.in_transaction:
            raise
        records.failed("actors", exc)


def _worker_had(conn, task_id, run_id):
    """Retained evidence that a worker process had this run. A review claim links a person's comments to a run too."""
    from hermes_cli import kanban_db as kb

    run = kb.get_run(conn, run_id)
    return (run is not None and not _session_claimed(conn, task_id, run_id) and bool(
        run.worker_pid or any(kb._latest_event(conn, task_id, kind, run_id) for kind in ("spawned", "worker_registered"))))


def _historical_proof(conn, task_id, payload, run_id, author, grant_id, cron_job):
    # Never attest old labels using the backfill process. A retained event has to
    # identify this exact comment; no nearest-time or author-only matches.
    if not isinstance(payload.get("author"), str) or payload["author"].strip() != author:
        return "none"
    if grant_id and payload.get("grant_id") == grant_id:
        return "grant"
    if cron_job and payload.get("cron_job") == cron_job:
        return "cron"
    return "run" if run_id and _worker_had(conn, task_id, run_id) else "none"


def backfill(conn, *, apply=False):
    """Count or fill missing stamps only. Already stamped rows (including replay) stand.

    A ruling author's comment with nothing to prove it stays unstamped: that is how ``find_ruled_parent`` knows a
    ruling from before the switch, and a 'none' here would take it back."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_worker_policy import RULING_AUTHORS

    if apply and record_switch.mode("actors") == "off":
        raise ValueError("enable records.actors before applying")
    counts = Counter()
    with records._reading("comment attribution"), kb.write_txn(conn) if apply else nullcontext():
        for table in ("tasks", "task_comments", "task_events", "task_runs", "board_identity"):
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                raise records.RecordsAbsent(table)
        if apply:
            schema.note_stamping(conn)
        events = {}
        # Import copies the entire archive before appending markers in one
        # transaction. The boundary is board-wide, including for later cards.
        copied = conn.execute("SELECT source_board_id FROM board_identity").fetchone()
        # A lost boundary on a copy cannot establish local provenance.
        for tid, run, raw, session, profile, eid, boundary in conn.execute(
                "SELECT e.task_id,e.run_id,e.payload,e.actor_session_id,e.actor_profile,e.id,"
                "MAX(CASE WHEN e.kind='imported' THEN e.id END) OVER () "
                "FROM task_events e LEFT JOIN tasks t ON t.id=e.task_id "
                "WHERE e.kind='imported' OR (e.kind='commented' AND t.status NOT IN ('done','archived'))"):
            if eid <= (boundary or 0) or (boundary is None and copied and copied[0]):
                continue
            payload = kb._json_dict(raw)
            # Older replay copied run ids but never the event actor.
            if payload.get("replayed") or not (session or profile) or (payload.get("grant_id") and not session):
                continue
            cid = payload.get("comment_id")
            if type(cid) is int:
                events[tid, cid] = payload, run
        for tid, cid, author, grant, job in conn.execute(
                "SELECT c.task_id,c.id,c.author,c.grant_id,c.cron_job FROM task_comments c JOIN tasks t ON t.id=c.task_id "
                "WHERE t.status NOT IN ('done','archived') AND c.actor_proof IS NULL"):
            payload, run = events.get((tid, cid), ({}, None))
            proof = _historical_proof(conn, tid, payload, run, author, grant, job)
            if proof == "none" and author.lower() in RULING_AUTHORS:
                continue
            fields = _fields(author, resolve(author), proof)
            counts[f"{fields[1]}/{proof}"] += 1
            if apply:
                conn.execute(_UPDATE, (*fields, cid))
    return dict(counts)


if __name__ == "__main__":
    from hermes_cli import kanban_db as kb

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write the missing stamps (default: dry run)")
    args = parser.parse_args()
    with kb.connect_closing() if args.apply else closing(kb.connect_readonly()) as conn:
        print("apply" if args.apply else "dry run", json.dumps(backfill(conn, apply=args.apply), sort_keys=True))