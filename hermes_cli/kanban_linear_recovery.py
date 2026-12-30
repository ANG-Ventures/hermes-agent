"""Read-only Linear inventory -> isolated record cache. Never enrolls or opens an execution DB.

The shipped v1 attachment is a projection, not a backup. Territory is the configured
workspace/team/URL namespace, not the old capture UUID (which v1 never sent). A paged
listing has no independent membership or revision witness. We publish only a validated
snapshot of the visible records and never claim completeness or freshness.
"""
from __future__ import annotations

import functools
import os
import re
import sqlite3
import sys
import tempfile
import uuid
from pathlib import Path

from hermes_cli import kanban_linear_rebuild as locks
from hermes_cli import kanban_linear_edges as edges
from hermes_cli import kanban_linear_identity as identity
from hermes_cli import kanban_linear_intake as intake
from hermes_cli import kanban_linear_part_wire as pw
from hermes_cli import kanban_linear_stage as stage
from hermes_cli import kanban_linear_transport as lt
from hermes_cli.kanban_linear_out import removed_kind


ATTRIBUTION_PROVENANCE = "attribution"
CERTIFIED, UNCERTIFIED = "checkpoint", "uncertified"


class RecoveryRefused(ValueError):
    """The provider records cannot safely produce a stage."""


def _checked(condition, reason):
    if not condition:
        raise RecoveryRefused(reason)


def location(board):
    """Resolve the one cache for a selected Linear board; not an arbitrary file selector."""
    from hermes_cli import kanban_backend_setting as settings, kanban_db as kb

    if not kb.linear_backend_configured():
        return None
    cfg = settings.linear_enrollment(board)
    if cfg is None:
        return None
    _checked(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", cfg["namespace"]), "invalid Linear namespace")
    enr = intake.Enrollment(cfg["namespace"], cfg["workspace_id"], cfg["team_id"])
    identity._check_enrollment(enr)
    path = kb.kanban_db_path(board)
    return path.with_name(path.name + ".linear-records.db"), enr, cfg


def show_reader(board):
    from hermes_cli.kanban_linear_show import StageShowReader

    target = location(board)
    if target is not None and os.path.lexists(target[0]):
        return StageShowReader(target[0], target[1], recovery=True)
    return None


def resolve_show(board, task_id):
    """Keep explicit selectors and pins authoritative; try stages before the bare-verb default."""
    from hermes_cli import kanban_board_select as kbsel, kanban_db as kb

    if not kb.linear_backend_configured() or kbsel.resolve_selector(board) is not None or kb.raw_db_pin():
        return kbsel.resolve_slug(board, verb="show", card_ids=(task_id,)), False
    try:
        return kb.board_of_task(task_id), False
    except kb.KanbanCardNotFound:
        staged = board_for_staged_task(task_id)
        if staged is not None:
            return staged, True
        if kbsel.bare_verb_policy() == kbsel.BARE_VERB_DEFAULT:
            return kb.DEFAULT_BOARD, False
        raise


def board_for_staged_task(task_id):
    """Derive a board only after the normal card lookup found no operational row."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_linear_stage_read import StageReadError, StageTaskNotFound, read_stage_show

    matches = []
    for board in kb.linear_backend_boards():
        reader = show_reader(board)
        if reader is None:
            continue
        try:
            read_stage_show(reader.path, reader.enrollment, task_id, recovery=True)
        except StageTaskNotFound:
            continue
        except (StageReadError, FileNotFoundError) as exc:
            raise RecoveryRefused(f"cannot derive board: Linear recovery cache for {board!r} is unreadable") from exc
        matches.append(board)
    _checked(len(matches) <= 1, "task is in multiple Linear recovery caches; pass --board explicitly")
    return matches[0] if matches else None


def _actor(node, field):
    value = node.get(field)
    return value.get("id") if isinstance(value, dict) and isinstance(value.get("id"), str) else None


def _check_excluded_links(iid, tid, links, excluded_tasks):
    """The child owns the edge. Skipping its text must not hide an included parent."""
    _checked(isinstance(links, dict), f"issue {iid}: missing excluded link index")
    for key, entry in links.items():
        parent, _, child = key.partition(">")
        _checked(parent in excluded_tasks and child == tid and parent != tid
                 and isinstance(entry, dict) and entry.get("key") == key and entry.get("kind") == "link",
                 f"issue {iid}: missing endpoint in excluded set")
        if "deleted" not in entry:
            state = entry.get("state")
            _checked(isinstance(state, dict) and (state.get("parent_id"), state.get("child_id")) == (parent, tid),
                     f"issue {iid}: malformed excluded link state")


def _read_comments(transport, app, checkpoint, withheld, seen_keys, seen_remote, node, comment_index):
    """``([staged comment], how many others)`` of one issue. ``withheld``: the comment ids that are not staged."""
    iid = node["id"]
    live = {}
    for comment in transport.recovery_children(node, "comments"):
        cid = comment.get("id")
        _checked(isinstance(cid, str) and intake._UUID_RE.fullmatch(cid) and cid not in seen_remote
                 and isinstance(comment.get("body"), str), f"issue {iid}: malformed or repeated comment")
        seen_remote.add(cid)
        live[cid] = comment
    comments, bound = [], set()
    for key, entry in comment_index.items():
        _checked(re.fullmatch(r"[1-9][0-9]{0,18}", key) and key not in seen_keys and isinstance(entry, dict),
                 f"issue {iid}: malformed or repeated migrated comment key")
        cid = entry.get("id")
        if key in withheld:
            seen_keys.add(key)
            continue   # its comment, if Linear has one, is counted as unbound
        _checked(isinstance(cid, str) and cid in live and cid not in bound,
                 f"issue {iid}: missing or multiply bound comment")
        comment = live[cid]
        _checked(_actor(comment, "user") == app, f"issue {iid}: missing or mismatched comment actor")
        body = comment["body"]
        # t_d94d416c: attribution rides only on an exact-v1 entry, both keys, values of the label and time shape
        # (lt.entry_attribution: the same strict parser the read-back and the upgrade use).
        _checked(lt.COMMENT_EXACT_V1 in entry
                 or not (lt.ATTRIBUTION_AUTHOR in entry or lt.ATTRIBUTION_TIME in entry),
                 f"issue {iid}: attribution on a legacy comment entry")
        try:
            attr = lt.entry_attribution(entry)
        except lt.TransportRefused as exc:
            raise RecoveryRefused(f"issue {iid}: unsafe or malformed comment attribution") from exc
        if lt.COMMENT_EXACT_V1 in entry:
            _checked(lt.entry_is(entry, cid, body, attr),
                     f"issue {iid}: exact comment body or index differs")
        else:
            # With a witness, the independent comparison covers IDs and every body byte.
            # A legacy normalized digest is then a locator only, never the proof.
            _checked(set(entry) == {"id", "h"} and isinstance(entry["h"], str)
                     and re.fullmatch(r"[A-Za-z0-9_-]{43}", entry["h"])
                     and (checkpoint or entry["h"] == lt.comment_hash(body)),
                     f"issue {iid}: legacy comment differs or cannot be read")
        seen_keys.add(key)
        bound.add(cid)
        exact = {lt.COMMENT_EXACT_V1: entry[lt.COMMENT_EXACT_V1]} if lt.COMMENT_EXACT_V1 in entry else {}
        if attr is not None:
            exact[lt.ATTRIBUTION_AUTHOR], exact[lt.ATTRIBUTION_TIME] = attr
        comments.append({"id": int(key), "remote_id": cid, "body": body, **exact})
    return sorted(comments, key=lambda c: c["id"]), len(live) - len(bound)


class _Parts:
    """The further parts of the cards' comments (kanban_linear_parts), kept until every card has been read: a listing
    has no order."""

    def __init__(self, prefix):
        self.prefix, self.found = prefix, {}   # (card, part) -> (issue id, comments, unbound)

    def take(self, iid, attachment, skipped, read):
        """True when the issue is a part. Not read when its card is in ``skipped``."""
        named, raw = pw.named_by(attachment["url"], self.prefix), attachment["metadata"]
        if named is None:
            _checked(not pw.is_record(raw), f"issue {iid}: inconsistent or duplicate comment part")
            return False
        _checked(pw.is_record(raw) and named == (raw.get("task_id"), raw.get("part")) and type(raw["part"]) is int
                 and isinstance(raw.get("comments"), dict) and named not in self.found,
                 f"issue {iid}: inconsistent or duplicate comment part")
        if named[0] not in skipped:
            self.found[named] = (iid, *read(raw["comments"]))
        return True

    @staticmethod
    def named(raw, iid):
        try:
            return pw.listed(raw)
        except ValueError as exc:
            raise RecoveryRefused(f"issue {iid}: malformed list of comment parts") from exc

    def join(self, seen_tasks, named_parts, details):
        """Every part a card names must be there, as the issue it names, and every part must have its card."""
        for tid, listed in sorted(named_parts.items()):
            for part, iid in sorted(listed.items()):
                _checked((tid, part) in self.found and self.found[(tid, part)][0] == iid,
                         f"card {tid}: part {part} of its comments (issue {iid}) is missing from Linear")
        for (tid, part), (iid, comments, unbound) in sorted(self.found.items()):
            _checked(tid in seen_tasks, f"issue {iid}: part {part} of card {tid}, which is missing from Linear")
            detail = details[seen_tasks[tid]]
            detail["comments"] = sorted(detail["comments"] + comments, key=lambda c: c["id"])
            detail["unbound_comments"] += unbound


def _inventory(transport, enrollment, checkpoint=False, excluded=frozenset(), withheld=None):
    """``excluded``: (task id, issue id) pairs a clean checkpoint committed by identity. Each must be read exactly
    once, as that exact pair, and is then skipped before its text is looked at (it is never staged).
    ``withheld`` (t_21816ec3): the checkpoint's names of texts Linear was never sent. What Linear holds under such a
    name (an older text, or a write whose reply was lost) is not staged: a card whose own title or body is named
    becomes a stub, with the comments and links that are not named. Its issue must be there when the checkpoint says
    Linear confirmed one."""
    from hermes_cli.kanban_linear_checkpoint import STUB_TITLE, Withheld

    withheld = withheld or Withheld()
    scope = (enrollment.enrollment_id, enrollment.workspace_id, enrollment.team_id)
    prefix = f"{lt.URL_ROOT}{transport.namespace}/"
    issues, bindings, texts, details, relations = [], [], {}, {}, []
    seen_issues, seen_tasks, seen_comments, seen_remote_comments = set(), {}, set(), set()
    seen_excluded = set()
    excluded_tasks = {tid for tid, _ in excluded}
    pending_links = []
    parts, named_parts = _Parts(prefix), {}
    unscoped = 0
    app = getattr(transport, "me", None)
    _checked(isinstance(app, str) and app, "viewer actor is missing or malformed")
    for node in transport.recovery_issues():
        iid = node.get("id")
        _checked(isinstance(iid, str) and intake._UUID_RE.fullmatch(iid) and iid not in seen_issues,
                 "malformed or repeated issue ID in inventory")
        seen_issues.add(iid)
        attachments = list(transport.recovery_children(node, "attachments"))
        _checked(all(isinstance(a.get("url"), str) for a in attachments), f"issue {iid}: unreadable attachments")
        candidates = [a for a in attachments if a["url"].startswith(prefix)]
        if not candidates:
            # V1 has no independent namespace binding. This issue is unscoped, not known to be unrelated:
            # the same view could be an unrelated issue or a migrated issue that lost its only attachment.
            unscoped += 1
            continue
        _checked(len(candidates) == 1, f"issue {iid}: ambiguous attachment provenance")
        attachment = candidates[0]
        _checked(_actor(attachment, "creator") == app, f"issue {iid}: missing or mismatched attachment creator")
        raw = attachment.get("metadata")
        _checked(isinstance(raw, dict), f"issue {iid}: unreadable attachment metadata")
        # An issue the app created, or a person's issue the board took in (native intake, t_4cc00b6b): the app's own
        # record on it names exactly this issue. Anything else is not ours to recover.
        _checked(_actor(node, "creator") == app or raw.get("native") == iid,
                 f"issue {iid}: ambiguous attachment provenance")
        read_comments = functools.partial(_read_comments, transport, app, checkpoint, withheld.comments, seen_comments,
                                          seen_remote_comments)
        if parts.take(iid, attachment, excluded_tasks | withheld.unread_cards, functools.partial(read_comments, node)):
            continue
        tid = raw.get("task_id")
        card = raw.get("card")
        if isinstance(tid, str) and tid in withheld.unread_cards and candidates[0]["url"] == prefix + tid:
            continue   # its create has no known outcome: the checkpoint names it, unread
        _checked(raw.get("schema") == lt.SCHEMA and isinstance(tid, str) and candidates[0]["url"] == prefix + tid
                 and isinstance(card, dict) and card.get("id") == tid and tid not in seen_tasks
                 and not any(tid == t for t, _ in seen_excluded),
                 f"issue {iid}: inconsistent or duplicate migrated identity")
        if tid in excluded_tasks:
            _checked((tid, iid) in excluded, f"issue {iid}: excluded identity bound to another issue")
            _check_excluded_links(iid, tid, raw.get("links"), excluded_tasks)
            seen_excluded.add((tid, iid))
            continue
        stub = tid in withheld.stubs
        # A legacy `body` field could have been rewritten by Linear; only `src` preserves source bytes.
        _checked(stub or isinstance(card.get("title"), str) and isinstance(card.get("src"), str)
                 and isinstance(node.get("title"), str) and node["title"] == card["title"]
                 and "description" in node and (node["description"] is None or isinstance(node["description"], str))
                 and (checkpoint or lt._same(node["description"], card["src"])),
                 f"issue {iid}: source text missing or differs")
        seen_tasks[tid] = iid
        issues.append(identity.ScopedIssue(*scope, iid, identity.MIGRATED))
        bindings.append(identity.MigrationBinding(*scope, iid, tid))
        texts[iid] = (STUB_TITLE, None) if stub else (card["title"], card["src"])

        comment_index, links = raw.get("comments"), raw.get("links")
        _checked(isinstance(comment_index, dict) and isinstance(links, dict), f"issue {iid}: missing record indexes")
        comments, unbound = read_comments(node, comment_index)
        details[iid] = {"comments": comments, "unbound_comments": unbound, "removed_links": []}
        named_parts[tid] = parts.named(raw, iid)
        if tid in withheld.by_card:
            details[iid]["withheld"] = withheld.detail(tid)
        if stub:   # neither its text nor its status and priority in Linear are the card's current ones
            pending_links.append((iid, tid, links))
            continue
        if checkpoint:
            details[iid]["checkpoint_stored_description"] = node["description"]
        if checkpoint or "status" in card or "priority" in card:
            _checked(type(card.get("status")) is str and card["status"] in lt.CARD_STATUSES
                     and type(card.get("priority")) is int,
                     f"issue {iid}: record status or priority unreadable")
            details[iid]["record_status"], details[iid]["record_priority"] = card["status"], card["priority"]
        pending_links.append((iid, tid, links))

    parts.join(seen_tasks, named_parts, details)
    for tid, iid in withheld.issues.items():
        _checked(seen_tasks.get(tid) == iid, f"card {tid}: its issue {iid} is missing")
    for tid in sorted(withheld.stubs - set(seen_tasks)):
        # No issue in Linear: a private placeholder id carries the stub in the stage, and `show` reports no issue.
        iid = seen_tasks[tid] = str(uuid.uuid5(uuid.NAMESPACE_URL, prefix + tid))
        issues.append(identity.ScopedIssue(*scope, iid, identity.MIGRATED))
        bindings.append(identity.MigrationBinding(*scope, iid, tid))
        texts[iid] = (STUB_TITLE, None)
        details[iid] = {"comments": [], "unbound_comments": 0, "removed_links": [],
                        "withheld": {**withheld.detail(tid), "issue_absent": True}}
    for iid, tid, links in pending_links:
        for key, entry in links.items():
            parent, sep, child = key.partition(">")
            _checked(sep and child == tid and edges._TASK_ID_RE.fullmatch(parent) and parent != child
                     and isinstance(entry, dict) and entry.get("key") == key and entry.get("kind") == "link",
                     f"issue {iid}: malformed link or missing endpoint")
            # Before active or deleted handling: an edge from an excluded record onto an included one crosses.
            _checked(parent not in excluded_tasks, f"issue {iid}: link crosses the excluded identity set")
            if key in withheld.links:
                continue
            if "deleted" in entry:
                # Only a surviving child is needed for a removal; it never enters the active graph.
                try:
                    kind = removed_kind(key, entry)
                except ValueError as exc:
                    raise RecoveryRefused(f"issue {iid}: invalid link tombstone") from exc
                details[iid]["removed_links"].append({"id": parent, "kind": kind})
                continue
            state = entry.get("state")
            _checked(parent in seen_tasks, f"issue {iid}: missing endpoint")
            _checked(isinstance(state, dict) and set(entry) == {"key", "kind", "state"}
                     and (state.get("parent_id"), state.get("child_id")) == (parent, tid),
                     f"issue {iid}: malformed link state")
            # A single snapshot at position 1, NOT a reconstruction of provider revision history.
            relations.append(edges.RelationRecord(*scope[1:], seen_tasks[parent], iid, state.get("kind"), 1, True))
        details[iid]["removed_links"].sort(key=lambda link: link["id"])
    _checked(seen_excluded == set(excluded),
             f"excluded record missing (expected={len(excluded)} read={len(seen_excluded)})")
    _checked(issues, f"no recoverable records found (unscoped_issues={unscoped})")
    return issues, bindings, relations, texts, details, unscoped


def _verify_destination(path, enrollment):
    from hermes_cli.kanban_linear_stage_read import StageReadError, StageTaskNotFound, read_stage_show

    _checked(not path.is_symlink(), "recovery destination is not a recovery cache (symlink)")
    try:
        # The reader validates the entire file and scope before looking up the impossible task ID.
        read_stage_show(path, enrollment, "", recovery=True)
    except StageTaskNotFound:
        return
    except (StageReadError, FileNotFoundError) as exc:
        raise RecoveryRefused("recovery destination is not a recovery cache for this enrollment") from exc
    raise RecoveryRefused("recovery destination is not a recovery cache")


def guard_destination(path):
    """No I/O: the operational DB beside the sidecar (never opened) must not resolve, after symlinks, into a
    protected live root, including the root itself, where the default board's sidecar sits outside kanban/boards/."""
    from hermes_cli import kanban_db as kb

    suffix = ".linear-records.db"
    _checked(path.name.endswith(suffix), "recovery destination is not a recovery cache")
    operational = path.name[:-len(suffix)]
    try:
        parent = path.parent.resolve(strict=False)
        path.with_name(operational).resolve(strict=False)
    except RuntimeError as exc:
        raise RecoveryRefused("cannot resolve recovery destination") from exc
    if parent in kb._production_kanban_roots():
        kb._refuse_live_kanban_write(parent, parent, "publish a recovery cache at the live root")
    kb._assert_live_board_tree_write_allowed(parent)
    kb._assert_live_board_write_allowed(path.with_name(operational))
    kb._assert_live_board_write_allowed(parent / operational)
    return parent / path.name


def rebuild(path, enrollment, transport=None, *, bind=None, board=None, settings=None):
    """Publish a validated visible stage atomically; errors leave any previous stage intact."""
    cache_parent = path.parent
    path = guard_destination(path)
    operational = cache_parent / path.name.removesuffix(".linear-records.db")
    path.parent.mkdir(parents=True, exist_ok=True)
    with locks.board_sync_lock(str(path)):
        replacing = os.path.lexists(path)
        if replacing:
            _verify_destination(path, enrollment)
        from hermes_cli import kanban_linear_checkpoint as cp
        canonical = cp.operational_path(operational) if board is not None else operational
        witness_path = cp._path(canonical)
        witness = cp.read(witness_path) if board is not None else None
        if board is not None and witness is None and canonical != operational.absolute():
            _checked(not os.path.lexists(cp._path(path.with_name(operational.name)))
                     and not settings.get(cp.KEY), "checkpoint missing at canonical operational path")
        if board is not None:
            # The stage stays beside the configured board name. Its witness lock
            # may be in a different directory, which must pass the same guard,
            # including when no witness exists yet (the fence creates the lock).
            from hermes_cli import kanban_db as kb
            kb._assert_live_board_tree_write_allowed(canonical.parent)
            kb._assert_live_board_write_allowed(canonical)
        if witness is not None:
            _checked(witness["scope"] == cp.scope(board, settings), "checkpoint scope mismatch")
            _checked(witness["state"] == "clean", f"checkpoint is {witness['state']}")
            _checked(witness["version"] == cp.FORMAT, cp.LEGACY_FORMAT)
        if bind is not None:
            transport = bind()
        excluded = cp.excluded_pairs(witness)
        issues, bindings, relations, texts, details, unscoped = _inventory(
            transport, enrollment, witness is not None, excluded,
            cp.Withheld((witness or {}).get(cp.TEXTS), (witness or {}).get(cp.AS_OF)))
        as_of = (witness or {}).get(cp.AS_OF)
        with tempfile.TemporaryDirectory(prefix=".linear-rebuild-", dir=path.parent) as scratch:
            candidate = Path(scratch) / "records.db"
            if witness is not None:
                rows = cp.visible_rows(bindings, relations, texts, details)
                _checked(cp.digest(witness, rows) == witness["digest"], "inventory does not match checkpoint")
                for detail in details.values():
                    detail.pop("checkpoint_stored_description", None)   # a stub has none
                past = witness.get(cp.PAST_CAP, {}).get("cards", {})   # t_e4777f23: the rebuilt card says so itself
                masked = {}   # t_1e895c38: and which of its texts end at a mark
                for card, field, _, lines in witness.get(cp.MASKED, ()):
                    masked.setdefault(card, []).append([field, lines])
                for binding in bindings:
                    if binding.task_id in past:
                        details[binding.issue_id][cp.PAST_CAP] = past[binding.task_id]
                    if binding.task_id in masked:
                        details[binding.issue_id][cp.MASKED] = masked[binding.task_id]
                    if as_of:
                        details[binding.issue_id][cp.AS_OF] = [as_of["at"], *as_of["cards"].get(binding.task_id, (0, 0, 0))]
            # t_d94d416c: attribution provenance is the checkpoint comparison above, nothing else: certified only when
            # the witness digest (which binds author and created_at) matched; otherwise only an uncertified record.
            for detail in details.values():
                for comment in detail["comments"]:
                    if lt.ATTRIBUTION_AUTHOR in comment:
                        comment[ATTRIBUTION_PROVENANCE] = CERTIFIED if witness is not None else UNCERTIFIED
            result = stage.stage_file(candidate, enrollment, issues, bindings, relations, texts, details=details)
            # Serialize final comparison and stage publication with pre-commit
            # invalidation, including the absent-to-opted-in transition.
            import contextlib
            fence = locks.board_sync_lock(str(witness_path)) if board is not None else contextlib.nullcontext()
            with fence:
                if board is not None:
                    _checked(cp.operational_path(operational) == canonical, "operational path changed during recovery")
                    _checked(cp.read(witness_path) == witness, "checkpoint changed during recovery")
                if replacing:
                    _verify_destination(path, enrollment)
                    os.replace(candidate, path)
                else:
                    os.link(candidate, path)  # atomically publish without clobbering a newly created destination
    return (result, sum(len(d["comments"]) for d in details.values()),
            sum(len(d["removed_links"]) for d in details.values()), unscoped,
            "partial-as-of-checkpoint" if as_of else "matched-to-checkpoint" if witness is not None else "unknown",
            len(excluded),
            cp.withheld_count(witness) if witness is not None else "unknown",
            witness.get(cp.TEXTS) if witness is not None else "unknown",
            (witness or {}).get(cp.PAST_CAP, {}).get("cards", {}),
            as_of and {**as_of, "absent": set(as_of["cards"]) - {b.task_id for b in bindings}})


def recover_verb(board: str, *, post=None, token_source=None) -> int:
    """``linear-sync --rebuild``: stage what Linear holds of ``board``, say what that is; exit 3: refused."""
    from agent.delegation_context import kanban_path_is_fenced
    from hermes_cli import kanban_db as kb, kanban_linear_say as say, linear_client as lc
    from hermes_cli.kanban import _err

    try:
        target = location(board)
        if target is None:
            return _err("kanban: recovery refused: this board is not configured for Linear", 2)
        path, enrollment, settings = target
        if kanban_path_is_fenced(kb.kanban_db_path(board)) or kanban_path_is_fenced(path):
            return _err("kanban: delegate_task child contexts cannot rebuild this board", 2)
        kb._assert_live_board_tree_write_allowed(path.parent)
        def bind():
            return lt.build(settings, post=post or lc.http_post, token_source=token_source, board=board).bind_recovery()

        result, comments, removals, unscoped, completeness, excluded, withheld, texts, past, as_of = rebuild(
            path, enrollment, bind=bind, board=board, settings=settings)
    except (lt.LinearError, lt.TransportRefused, lc.TokenRefused, lc.TokenPaced, ValueError, OSError,
            kb.LiveBoardWriteRefused, stage.StageStateError, sqlite3.Error) as exc:
        return _err(f"kanban: recovery refused; completeness=unknown: {exc}", 3)
    print(f"recovery: staged={result.cards} comments={comments} active_links={result.active_edges} "
          f"removed_pairs={removals} unscoped_issues={unscoped} "
          f"withheld_texts={texts if texts == 'unknown' else len((texts or {}).get('texts', ()))} "
          f"excluded={excluded} withheld={withheld} "
          f"completeness={completeness}; freshness=unknown; visible records only, not dispatchable")
    sys.stdout.write(say.not_recovered(as_of, past, texts))
    return 0
