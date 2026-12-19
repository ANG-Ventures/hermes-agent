"""Read-only Linear inventory -> isolated record cache. Never enrolls or opens an execution DB.

The shipped v1 attachment is a projection, not a backup. Territory is the configured
workspace/team/URL namespace, not the old capture UUID (which v1 never sent). A paged
listing has no independent membership or revision witness. We publish only a validated
snapshot of the visible records and never claim completeness or freshness.
"""
from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from hermes_cli import kanban_linear_rebuild as locks
from hermes_cli import kanban_linear_edges as edges
from hermes_cli import kanban_linear_identity as identity
from hermes_cli import kanban_linear_intake as intake
from hermes_cli import kanban_linear_stage as stage
from hermes_cli import kanban_linear_transport as lt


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


def _inventory(transport, enrollment):
    scope = (enrollment.enrollment_id, enrollment.workspace_id, enrollment.team_id)
    prefix = f"{lt.URL_ROOT}{transport.namespace}/"
    issues, bindings, texts, details, relations = [], [], {}, {}, []
    seen_issues, seen_tasks, seen_comments, seen_remote_comments = set(), {}, set(), set()
    pending_links = []
    app = getattr(transport, "me", None)
    _checked(isinstance(app, str) and app, "viewer actor is missing or malformed")
    for node in transport.recovery_issues():
        iid = node.get("id")
        _checked(isinstance(iid, str) and intake._UUID_RE.fullmatch(iid) and iid not in seen_issues,
                 "malformed or repeated issue ID in inventory")
        seen_issues.add(iid)
        actor = _actor(node, "creator")
        attachments = list(transport.recovery_children(node, "attachments"))
        _checked(all(isinstance(a.get("url"), str) for a in attachments), f"issue {iid}: unreadable attachments")
        candidates = [a for a in attachments if a["url"].startswith(prefix)]
        if not candidates:
            _checked(actor and (actor != app or any(a["url"].startswith(lt.URL_ROOT) for a in attachments)),
                     f"issue {iid}: missing integration attachment or creator")
            continue  # native admission and other namespaces are not recovery
        _checked(len(candidates) == 1 and actor == app, f"issue {iid}: ambiguous attachment provenance")
        raw = candidates[0].get("metadata")
        _checked(isinstance(raw, dict), f"issue {iid}: unreadable attachment metadata")
        tid = raw.get("task_id")
        card = raw.get("card")
        _checked(raw.get("schema") == lt.SCHEMA and isinstance(tid, str) and candidates[0]["url"] == prefix + tid
                 and isinstance(card, dict) and card.get("id") == tid and tid not in seen_tasks,
                 f"issue {iid}: inconsistent or duplicate migrated identity")
        # A legacy `body` field could have been rewritten by Linear; only `src` preserves source bytes.
        _checked(isinstance(card.get("title"), str) and isinstance(card.get("src"), str)
                 and isinstance(node.get("title"), str) and node["title"] == card["title"]
                 and "description" in node and (node["description"] is None or isinstance(node["description"], str))
                 and lt._same(node["description"], card["src"]), f"issue {iid}: source text missing or differs")
        seen_tasks[tid] = iid
        issues.append(identity.ScopedIssue(*scope, iid, identity.MIGRATED))
        bindings.append(identity.MigrationBinding(*scope, iid, tid))
        texts[iid] = (card["title"], card["src"])

        comment_index, links = raw.get("comments"), raw.get("links")
        _checked(isinstance(comment_index, dict) and isinstance(links, dict), f"issue {iid}: missing record indexes")
        live = {}
        for comment in transport.recovery_children(node, "comments"):
            cid = comment.get("id")
            _checked(isinstance(cid, str) and intake._UUID_RE.fullmatch(cid) and cid not in seen_remote_comments
                     and isinstance(comment.get("body"), str), f"issue {iid}: malformed or repeated comment")
            seen_remote_comments.add(cid)
            live[cid] = comment
        comments, bound = [], set()
        for key, entry in comment_index.items():
            _checked(re.fullmatch(r"[1-9][0-9]{0,18}", key) and key not in seen_comments and isinstance(entry, dict),
                     f"issue {iid}: malformed or repeated migrated comment key")
            cid = entry.get("id")
            _checked(isinstance(cid, str) and cid in live and cid not in bound,
                     f"issue {iid}: missing or multiply bound comment")
            comment = live[cid]
            _checked(_actor(comment, "user") == app
                     and entry.get("h") == lt.comment_hash(comment["body"]),
                     f"issue {iid}: migrated comment differs or cannot be verified")
            seen_comments.add(key)
            bound.add(cid)
            comments.append({"id": int(key), "remote_id": cid, "body": comment["body"]})
        details[iid] = {"comments": sorted(comments, key=lambda c: c["id"]),
                        "unbound_comments": len(live) - len(bound), "removed_parents": []}
        pending_links.append((iid, tid, links))

    for iid, tid, links in pending_links:
        for key, entry in links.items():
            parent, sep, child = key.partition(">")
            _checked(sep and child == tid and parent in seen_tasks and parent != child and isinstance(entry, dict)
                     and entry.get("key") == key and entry.get("kind") == "link",
                     f"issue {iid}: malformed link or missing endpoint")
            if entry == {"kind": "link", "key": key, "deleted": True} and entry["deleted"] is True:
                # V1 says the pair is absent, but no surviving field tells us its previous kind.
                details[iid]["removed_parents"].append(parent)
                continue
            state = entry.get("state")
            _checked(isinstance(state, dict) and set(entry) == {"key", "kind", "state"}
                     and (state.get("parent_id"), state.get("child_id")) == (parent, tid),
                     f"issue {iid}: malformed link state")
            # A single snapshot at position 1, NOT a reconstruction of provider revision history.
            relations.append(edges.RelationRecord(*scope[1:], seen_tasks[parent], iid, state.get("kind"), 1, True))
        details[iid]["removed_parents"].sort()
    _checked(issues, "no recoverable records found")
    return issues, bindings, relations, texts, details


def rebuild(path, enrollment, transport):
    """Publish one complete local stage atomically; errors leave any previous stage intact."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with locks.board_sync_lock(str(path)):
        issues, bindings, relations, texts, details = _inventory(transport, enrollment)
        with tempfile.TemporaryDirectory(prefix=".linear-rebuild-", dir=path.parent) as scratch:
            candidate = Path(scratch) / "records.db"
            result = stage.stage_file(candidate, enrollment, issues, bindings, relations, texts, details=details)
            os.replace(candidate, path)
    return result, sum(len(d["comments"]) for d in details.values()), sum(len(d["removed_parents"]) for d in details.values())
