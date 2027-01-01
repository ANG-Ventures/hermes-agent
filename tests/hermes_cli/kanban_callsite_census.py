"""Call-site / connection census of the two public kanban surfaces (store slice 1, S1-A).

Walks ``tools/kanban_tools.py`` (the worker tools + env bridges) and
``hermes_cli/kanban.py`` (the CLI) with ``ast`` and records, per enclosing
function, every place a board connection is opened, every call that hands a
board connection to another function (any positional argument OR a ``conn=``
keyword), and every raw SQL statement run on a connection. Callees are resolved
through the file's own import aliases -- module-level and function-level
``import``/``from ... import``, ``import ... as``, and the ``(kb, conn)`` pair the
worker tools' ``_board`` context yields -- so ``kb.add_comment(conn, ...)``,
``kbd.heartbeat_worker(conn, ...)`` and a bare imported ``resolve_workspace(conn)``
all land on their defining module.

Each connection-taking callee carries ONE audited class (``CALLEE_CLASS``):

* ``record``          reads/writes the card record (title, body, status, comments,
                      links, attachments, runs read for display) -- the store
                      protocol candidates;
* ``claim_liveness``  claim, review claim, reclaim, heartbeats: SQLite in every
                      backend (owner decision D4) but called per card;
* ``local_policy``    a validation/policy read that needs the connection but owns
                      no record (comment validation, gates, guards);
* ``local_only``      card-local settings SQLite keeps in every backend (lane and
                      model overrides, notify subscriptions, workspace, schedule
                      wake, operator gates);
* ``admin``           board-wide or multi-card administration that stays off any
                      record adapter (dispatcher tick, repair, gc, placement, import);
* ``surface_helper``  a helper defined in one of the two surface files; its own
                      calls are censused under its own name;
* ``record_store``    ``SqliteRecordStore(conn)``: the record adapter built on the
                      handle the surface already holds (store slice 1, S1-C1/S1-C2).

A record call routed through that adapter (``store = kb.SqliteRecordStore(conn)``
then ``store.get_task(tid)``, or the inline ``kb.SqliteRecordStore(conn).get_task``)
is a ``store`` row whose callee is the ``kanban_db`` function the method forwards to.

``imported_handlers`` lists the CLI verbs whose handler lives in another module
(``dispatch`` -> ``kanban_ops``); their connection use is not in this census.

A callee with no class makes ``test_kanban_callsite_map_is_current`` fail: a new
connection-taking call is classified here before it lands.

Usage::

    python -m tests.hermes_cli.kanban_callsite_census           # print the map
    python -m tests.hermes_cli.kanban_callsite_census --write   # refresh the fixture
    python -m tests.hermes_cli.kanban_callsite_census --lines   # with line numbers (not stored)
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Optional

REPO = Path(__file__).resolve().parents[2]
SURFACES = ("tools/kanban_tools.py", "hermes_cli/kanban.py")
MAP_PATH = Path(__file__).parent / "fixtures" / "kanban_callsite_map.json"

# Calls that OPEN a board connection (origin of every handle below).
CONNECTION_OPENERS = {
    "hermes_cli.kanban_db.connect", "hermes_cli.kanban_db.connect_closing",
    "hermes_cli.kanban_db_connect.connect", "hermes_cli.kanban_db_connect.connect_closing",
    "tools.kanban_tools._board",
}

# Names a function parameter or local may carry a board connection under.
STORE_CLASS = "hermes_cli.kanban_db.SqliteRecordStore"
STORE_ALIAS = "<store:hermes_cli.kanban_db>"


def _is_handle_name(name: str) -> bool:
    return name == "conn" or name.endswith("_conn")


# --------------------------------------------------------------------------
# audited classification (module.function -> class)
# --------------------------------------------------------------------------

_KB = "hermes_cli.kanban_db."
CALLEE_CLASS: dict[str, str] = {}


def _cls(cls: str, prefix: str, *names: str) -> None:
    for n in names:
        CALLEE_CLASS[prefix + n] = cls


_cls("record", _KB,
     # writes
     "create_task", "edit_task", "add_comment", "block_task", "unblock_task", "complete_task",
     "archive_task", "request_review", "request_changes", "request_sendback", "reopen_task",
     "reopen_review_task", "promote_task", "schedule_task", "triage_resolve_task", "assign_task",
     "reassign_task", "set_task_priority", "link_tasks", "unlink_tasks", "delete_archived_task",
     "recompute_ready", "requeue_task", "store_attachment_bytes", "delete_attachment",
     # reads
     "get_task", "list_tasks", "list_comments", "list_comments_after", "list_events", "list_runs",
     "latest_run", "latest_summary", "list_attachments", "get_attachment", "parent_ids", "child_ids",
     "parent_links", "child_links", "unsatisfied_parents", "build_worker_context",
     "explain_complete_refusal", "near_duplicate_warning", "task_graph_context", "task_graph_contexts",
     "max_event_id", "known_assignees", "board_stats")
# the review's additions: set_asap writes the card (priority); kanban_priority owns it
_cls("record", "hermes_cli.kanban_priority.", "set_asap")

_cls("claim_liveness", _KB,
     "claim_task", "claim_review_task", "gated_claim", "reclaim_task", "release_unbound_review_claim", "heartbeat_claim")
_cls("claim_liveness", "hermes_cli.kanban_db_dispatch.", "heartbeat_worker", "adopt_worker_pid")
# the auto-heartbeat bridge loops ``fn(conn, ...)`` over (kb.heartbeat_claim, kbd.heartbeat_worker)
_cls("claim_liveness", "tools.kanban_tools.", "<dynamic:fn>")

_cls("local_only", _KB,
     "apply_batch_route_writes", "arm_review_stale_alerts", "backfill_notify_sub_user_ids",
     "backfill_unhomed", "card_home_fields", "card_records", "clear_all_lane_model_overrides", "clear_lane_model_override",
     "clear_pin_flagship_reason", "created_skills_auto_added", "find_homeless_open_tasks",
     "find_stranded_by_triage", "get_lane_model_override", "list_lane_model_overrides", "own_cards",
     "pin_flagship_reason", "reset_stranded_workspace", "review_awaiting_human",
     "review_claim_run_for_session", "set_lane_model_override", "set_needs_input_page", "set_no_worker",
     "set_schedule_wake", "set_task_boomerang_wake", "set_task_model", "set_task_session",
     "set_task_skills", "stranded_workspace_candidates", "workspace_refusal_state")
_cls("local_only", "hermes_cli.kanban_db_notify.", "dedupe_notify_subs")

_cls("local_only", "hermes_cli.kanban_db.", "dedupe_notify_subs")  # facade re-export of the notify helper
_cls("local_only", "hermes_cli.kanban_db_notify.",
     "add_notify_sub", "list_notify_subs", "remove_notify_sub", "card_waker")
_cls("local_only", "hermes_cli.kanban_boomerang_default.", "wake_route")
_cls("local_only", "hermes_cli.kanban_task_actors.", "record_attachment_read")  # an audit row (t_4948f32a)
_cls("local_policy", "hermes_cli.kanban_records.", "placement_edit_view")  # the Studio-pin check of `kanban edit`
_cls("local_policy", "hermes_cli.kanban_requires_words.", "edit_preflight")  # the word check of `kanban edit`
_cls("local_only", "hermes_cli.kanban_records_schema.", "card_origin", "card_origins", "edit_card_origin")  # measurement (t_959718ee)
_cls("local_only", "hermes_cli.kanban_notify_thread.", "resolve_subscribe_thread", "resolve_unsubscribe_thread")
_cls("local_only", "hermes_cli.kanban_home_move.", "finish_move")  # notify subs follow the home (t_5b6e3fc2)
_cls("local_only", "hermes_cli.kanban_db_notify.", "rehome_card")  # home + subs move together (t_2bbc7cad)
_cls("local_only", "hermes_cli.kanban_db_workspace.", "set_workspace_path")
_cls("local_only", "hermes_cli.kanban_pause_hold.", "clear_card", "holds", "record_refusal")
_cls("local_only", "hermes_cli.kanban_requires_words.", "record_override")
_cls("local_only", "hermes_cli.kanban_linear_holds.", "holds")  # Linear bookkeeping of the board file, never the record
_cls("local_only", "hermes_cli.kanban_studio_browser_pin.", "record_override")
_cls("local_only", "hermes_cli.kanban_resources.",
     "kanban_run_resource", "list_resources", "mark", "outstanding", "release_finished")

_cls("local_policy", _KB, "enforce_operator_flag_gate", "_validate_comment_args")
# create's signature dedup / mint-breaker gate; the create path calls it read-only (record=False)
_cls("local_policy", _KB, "resolve_signature")
_cls("local_policy", _KB, "board_identity_matches")
_cls("local_policy", "hermes_cli.goals.", "kanban_handoff_rejection")
_cls("local_policy", "hermes_cli.kanban_lifecycle_guards.", "has_event_gate")   # may this card park without a date
_cls("local_policy", "hermes_cli.kanban_verb_input.", "build_coverage", "why_report")
_cls("local_policy", "hermes_cli.kanban_requires_inherit.", "not_inherited_note")
_cls("local_policy", "hermes_cli.kanban_handback_new_head.", "bounce_receipt", "bounced_note")
_cls("local_policy", "hermes_cli.kanban_parser.", "live_band_default")
_cls("local_policy", "hermes_cli.kanban_linear_out.", "linear_gate")  # Linear backend claim/delete gate (t_5d679c8f)
# the gate's one check of the board FILE (owner row, stored board, file identity); linear-sync calls it too (t_c373b737)
_cls("local_policy", "hermes_cli.kanban_linear_out.", "linear_settings")
# G1 (t_01ab9a51): one sqlite_master read of the board FILE, does it carry the Linear outbound tables
_cls("local_policy", "hermes_cli.kanban_db.", "linear_board_file")
# operator comments posted during a live run, held into the handback (t_b2884e4e)
_cls("local_policy", "hermes_cli.kanban_live_comments.", "handback_refusal", "poster_receipt", "record_context")

# the record adapter itself, built on the surface's own handle (S1-B; routed by S1-C1/S1-C2)
_cls("record_store", _KB, "SqliteRecordStore")

_cls("admin", "hermes_cli.kanban_archive_read.", "archived_rows")
_cls("admin", "hermes_cli.kanban_open_pr.", "find_done_with_open_pr")
_cls("admin", "hermes_cli.kanban_pr_owner.", "pr_card_map")
_cls("admin", "hermes_cli.kanban_swarm.", "create_swarm")
_cls("admin", "hermes_cli.kanban_placement_view.", "task_block")
_cls("admin", "hermes_cli.kanban_create_placement.", "preview_line")
# linear-sync (t_54d540be): board-wide Linear backend sync, under the board sync lock
_cls("admin", "hermes_cli.kanban_linear_in.", "ack_from_linear", "poll", "rebuild")
_cls("admin", "hermes_cli.kanban_linear_out.", "card_state", "enroll", "flush", "flush_cards")
# the one local send decision linear-sync filters its cards through, read only (t_c373b737 round 1)
_cls("admin", "hermes_cli.kanban_linear_out.", "conflict_hold", "sendable")
# the in-scope cards whose id cold recovery refuses, board-wide, read only (t_7cf15b0c)
_cls("admin", "hermes_cli.kanban_linear_out.", "unrecoverable_cards")
_cls("admin", "hermes_cli.kanban_linear_rebuild.", "unconfirmed")
# linear-sync quota pacing (t_bffe6909): is a first enrolment still going out (read only), and the intake lines
# of one inbound poll, moved out of kanban.py into kanban_linear_say (read only)
_cls("admin", "hermes_cli.kanban_linear_out.", "enrolling")
_cls("admin", "hermes_cli.kanban_linear_say.", "intake_report", "over_cap_bodies", "past_cap_text")
_cls("admin", "hermes_cli.kanban_linear_holds.", "let_go")   # linear-sync: refused closed cards leave its scope (t_49153e95)
_cls("admin", "hermes_cli.kanban_linear_moves.", "settle", "reconcile_status_requests")   # a person's status moves, in linear-sync (t_4ddd96ba)
_cls("admin", "hermes_cli.kanban_linear_out.", "status_hold")
_cls("admin", "hermes_cli.kanban_linear_person.", "keep_proof")   # linear-sync stores what it read of the team (t_003374ba)
# linear-sync builds its transport the gate's way: kanban_linear_transport.build(...).bind(conn) (t_c373b737)
_cls("admin", "hermes_cli.kanban.", "<dynamic:unbound.bind>")
# linear-unenrol / linear-release (t_87c7b92b): the drained unenrol with its poll run under the same sync lock hold,
# and the explicit conflict release; both board-level Linear backend operations on the verb's own handle
_cls("admin", "hermes_cli.kanban_linear_in.", "_run")
_cls("admin", "hermes_cli.kanban_linear_out.", "clear_conflict")
_cls("admin", "hermes_cli.kanban_linear_rebuild.", "unenrol")
# linear-sync P2 (t_a5c7df35): the enrolment's active-card disposition, refreshed in one write txn and printed
_cls("admin", "hermes_cli.kanban_linear_out.", "disposition", "disposition_text", "left_behind_text", "refresh_scope")
_cls("admin", _KB, "write_txn")
# linear-sync (t_51c4e13b): the relations people set in Linear, board-wide under the sync lock
_cls("admin", "hermes_cli.kanban_linear_relations.", "settle", "remove")
# linear-sync --dry-run: read the source into a disposable board, then detach checkpoint wiring only on the copy.
_cls("admin", "hermes_cli.kanban_db_connect.", "linear_dry_run_copy")
# linear-sync (t_b4a40ad9): the whole run, on the verb's own handle, under the lock ``linear-off`` waits for
_cls("admin", "hermes_cli.kanban_linear_switch.", "sync_run")
# and the check of the file it just enrolled (linear_settings, or the scratch copy's own enrollment)
_cls("local_policy", "hermes_cli.kanban_linear_switch.", "still_enrolled")
# The scratch copy's own capture enrollment (the live file passed linear_settings first).
_cls("admin", "hermes_cli.kanban_db_capture.", "enrollment")
# Board-wide checkpoint administration: prepare installs writer guards and marks the witness pending;
# publish verifies one confirmed local snapshot and writes the independent witness.
_cls("admin", "hermes_cli.kanban_linear_checkpoint.", "prepare", "publish", "bootstrap", "_present")
# linear-sync --attribution-upgrade (t_d94d416c): board-wide, under the board sync lock: the witness goes pending,
# changing receipts are dropped before their provider write, each read-back-confirmed record gets a new receipt
_cls("admin", "hermes_cli.kanban_linear_out.", "board_sync_lock")
_cls("admin", "hermes_cli.kanban_linear_checkpoint.", "invalidate", "forget", "confirm")
# and first, read only: does Linear hold a comment without its label that is in the archive, not on the board (t_938f87d7)?
_cls("admin", "hermes_cli.kanban_comment_archive.", "require_attributed")
# linear-secrets / linear-release-secret (t_a8b33652): the texts the secret redactor refuses, listed on a scratch copy,
# and the operator's release of one of them (its own table, no card record written)
_cls("admin", "hermes_cli.kanban_linear_secret_release.", "release")
# linear-sync: what somebody did in Linear to the board's issues and comments, board-wide (t_45676716)
_cls("admin", "hermes_cli.kanban_linear_drift.", "window", "check", "settle")
_cls("admin", "hermes_cli.kanban_linear_out.", "drift_stop")
# linear-sync's last step: attachments for links to finished cards, no kanban record read or written (t_d904a88a)
_cls("admin", "hermes_cli.kanban_linear_history.", "report")
# the live panel (t_3fe03113): reads the cards linear-sync confirmed, writes only its own card -> hash table
_cls("admin", "hermes_cli.kanban_linear_panel.", "sync")


def classify(callee: str) -> str:
    """The audited class of a connection-taking callee; a helper defined in one of the
    two surface files is ``surface_helper`` (its own calls are censused under its name)."""
    if callee in CALLEE_CLASS:
        return CALLEE_CLASS[callee]
    if "<dynamic:" in callee:
        return "UNCLASSIFIED"
    if any(callee.startswith(_module_of(rel) + ".") for rel in SURFACES):
        return "surface_helper"
    return "UNCLASSIFIED"


# --------------------------------------------------------------------------
# AST walk
# --------------------------------------------------------------------------

class _Scope:
    def __init__(self, parent: Optional["_Scope"]) -> None:
        self.parent = parent
        self.aliases: dict[str, str] = {}   # local name -> dotted target

    def resolve(self, name: str) -> Optional[str]:
        s: Optional[_Scope] = self
        while s is not None:
            if name in s.aliases:
                return s.aliases[name]
            s = s.parent
        return None


class Census(ast.NodeVisitor):
    def __init__(self, module: str, rel: str) -> None:
        self.module = module
        self.rel = rel
        self.scope = _Scope(None)
        self.func: list[str] = []
        self.rows: list[dict] = []
        self._defined: set[str] = set()

    # -- imports -----------------------------------------------------------
    def visit_Import(self, node: ast.Import) -> None:
        for a in node.names:
            if a.asname:
                self.scope.aliases[a.asname] = a.name
            else:
                self.scope.aliases[a.name.split(".")[0]] = a.name.split(".")[0]

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        base = node.module or ""
        if node.level:
            base = ".".join(self.module.split(".")[:-node.level] + ([base] if base else []))
        for a in node.names:
            local = a.asname or a.name
            self.scope.aliases[local] = f"{base}.{a.name}" if base else a.name

    # -- scopes ------------------------------------------------------------
    def _visit_func(self, node) -> None:
        self._defined.add(node.name)
        self.func.append(node.name)
        self.scope = _Scope(self.scope)
        if self.module == "tools.kanban_tools":
            # the tools' helpers take ``(kb, conn, ...)``: ``kb`` is the kanban_db module ``_board`` yields
            for a in node.args.args:
                if a.arg == "kb":
                    self.scope.aliases["kb"] = "hermes_cli.kanban_db"
        self.generic_visit(node)
        self.scope = self.scope.parent
        self.func.pop()

    visit_FunctionDef = _visit_func
    visit_AsyncFunctionDef = _visit_func

    def visit_With(self, node: ast.With) -> None:
        for item in node.items:
            call = item.context_expr
            target = item.optional_vars
            if (isinstance(call, ast.Call) and self._callee(call.func) == "tools.kanban_tools._board"
                    and isinstance(target, ast.Tuple) and len(target.elts) == 2
                    and isinstance(target.elts[0], ast.Name)):
                self.scope.aliases[target.elts[0].id] = "hermes_cli.kanban_db"
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        # ``store = kb.SqliteRecordStore(conn)``: ``store.<fn>(...)`` forwards to ``kanban_db.<fn>``
        if (len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, ast.Call) and self._callee(node.value.func) == STORE_CLASS):
            self.scope.aliases[node.targets[0].id] = STORE_ALIAS
        self.generic_visit(node)

    # -- calls -------------------------------------------------------------
    def _store_call(self, fn: ast.expr) -> Optional[str]:
        """The ``kanban_db`` function a record call through the store adapter forwards to."""
        if not isinstance(fn, ast.Attribute):
            return None
        base = fn.value
        if not ((isinstance(base, ast.Name) and self.scope.resolve(base.id) == STORE_ALIAS)
                or (isinstance(base, ast.Call) and self._callee(base.func) == STORE_CLASS)):
            return None
        if _KB + fn.attr in CALLEE_CLASS:
            return _KB + fn.attr
        # a method forwarding to another module's record function (set_asap -> kanban_priority)
        owners = [k for k, v in CALLEE_CLASS.items() if v == "record" and k.endswith("." + fn.attr)]
        return owners[0] if len(owners) == 1 else _KB + fn.attr

    def _callee(self, fn: ast.expr) -> Optional[str]:
        if isinstance(fn, ast.Name):
            target = self.scope.resolve(fn.id)
            if target:
                return target
            if self.module == "tools.kanban_tools" and fn.id in ("_board",):
                return "tools.kanban_tools._board"
            return f"{self.module}.{fn.id}" if fn.id.startswith("_") or fn.id in self._defined else None
        if isinstance(fn, ast.Attribute):
            parts = []
            cur = fn
            while isinstance(cur, ast.Attribute):
                parts.append(cur.attr)
                cur = cur.value
            if isinstance(cur, ast.Name):
                base = self.scope.resolve(cur.id)
                if base:
                    return ".".join([base] + list(reversed(parts)))
        return None

    def _where(self) -> str:
        return ".".join(self.func) or "<module>"

    def visit_Call(self, node: ast.Call) -> None:
        where = self._where()
        routed = self._store_call(node.func)
        if routed is not None:
            self.rows.append({"function": where, "kind": "store", "callee": routed, "line": node.lineno})
            self.generic_visit(node)
            return
        callee = self._callee(node.func)
        if callee in CONNECTION_OPENERS:
            self.rows.append({"function": where, "kind": "open", "callee": callee, "line": node.lineno})
        # raw SQL on a handle: <handle>.execute / executemany / executescript
        if (isinstance(node.func, ast.Attribute) and node.func.attr in ("execute", "executemany", "executescript")
                and isinstance(node.func.value, ast.Name) and _is_handle_name(node.func.value.id)):
            sql = node.args[0] if node.args else None
            head = "dynamic"
            if isinstance(sql, ast.Constant) and isinstance(sql.value, str):
                head = sql.value.strip().split(None, 1)[0].upper() if sql.value.strip() else "EMPTY"
            elif isinstance(sql, ast.JoinedStr):
                head = "fstring"
            self.rows.append({"function": where, "kind": "raw_sql", "callee": f"conn.{node.func.attr}:{head}",
                              "line": node.lineno})
        elif callee not in CONNECTION_OPENERS:
            if callee is None:
                # a call the aliases cannot name (``fn(conn, ...)`` over a tuple of functions):
                # still recorded, under its expression, so it needs an audited class too
                callee = f"{self.module}.<dynamic:{ast.unparse(node.func)}>"
            mode = None
            for i, arg in enumerate(node.args):
                if isinstance(arg, ast.Name) and _is_handle_name(arg.id):
                    # the worker tools' helpers take ``(kb, conn, ...)``: the handle is arg 1
                    mode = "positional" if i == 0 else f"positional_{i}"
                    break
            for kw in node.keywords:
                if kw.arg == "conn" and isinstance(kw.value, ast.Name) and _is_handle_name(kw.value.id):
                    mode = "keyword"
            if mode:
                self.rows.append({"function": where, "kind": "handle", "callee": callee, "mode": mode,
                                  "line": node.lineno})
        self.generic_visit(node)


def _lazy_handler_aliases(node: ast.stmt, scope: _Scope) -> None:
    """``for _name in ("_cmd_x", ...): globals()[_name] = _lazy_handler("mod", _name)``
    binds each name to ``mod.<name>`` (the CLI's lazy imported command handlers)."""
    if not (isinstance(node, ast.For) and isinstance(node.iter, (ast.Tuple, ast.List))
            and len(node.body) == 1 and isinstance(node.body[0], ast.Assign)):
        return
    value = node.body[0].value
    if (isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "_lazy_handler"
            and value.args and isinstance(value.args[0], ast.Constant)):
        for elt in node.iter.elts:
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                scope.aliases[elt.value] = f"{value.args[0].value}.{elt.value}"


def _imported_handlers(tree: ast.Module, c: "Census") -> dict[str, str]:
    """CLI verbs whose ``_HANDLERS`` entry is defined in ANOTHER module (``dispatch`` ->
    ``kanban_ops``): their connection use is outside this census and stays off any record
    adapter until it is audited on its own."""
    out: dict[str, str] = {}
    for node in tree.body:
        if (isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "_HANDLERS"
                                                 for t in node.targets)
                and isinstance(node.value, ast.Dict)):
            for k, v in zip(node.value.keys, node.value.values):
                if isinstance(k, ast.Constant) and isinstance(v, ast.Name):
                    target = c.scope.resolve(v.id)
                    if target and not target.startswith("hermes_cli.kanban."):
                        out[k.value] = target
    return dict(sorted(out.items()))


def _module_of(rel: str) -> str:
    return rel[:-3].replace("/", ".")


def census(repo: Path = REPO) -> dict:
    out: dict = {"surfaces": {}, "callee_class": {}}
    all_callees: set[str] = set()
    for rel in SURFACES:
        tree = ast.parse((repo / rel).read_text(encoding="utf-8-sig"), filename=rel)
        c = Census(_module_of(rel), rel)
        # function-level imports are visited in order; pre-pass module-level aliases first
        for node in tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                c.visit(node)
            _lazy_handler_aliases(node, c.scope)
            # ``kbd = Module("hermes_cli.kanban_db_dispatch")``: the CLI's lazy module binding
            if (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                    and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name)
                    and c.scope.resolve(node.value.func.id) == "hermes_cli.kanban_lazy.Module"
                    and node.value.args and isinstance(node.value.args[0], ast.Constant)):
                c.scope.aliases[node.targets[0].id] = node.value.args[0].value
            # functions defined later in the file are still this file's helpers
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                c._defined.add(node.name)
        c.visit(tree)
        counts: Counter = Counter()
        for r in c.rows:
            key = (r["function"], r["kind"], r["callee"], r.get("mode", ""))
            counts[key] += 1
            if r["kind"] in ("handle", "store"):
                all_callees.add(r["callee"])
        per_fn: dict = defaultdict(list)
        for (fn, kind, callee, mode), n in sorted(counts.items()):
            entry = {"kind": kind, "callee": callee, "count": n}
            if mode:
                entry["mode"] = mode
            per_fn[fn].append(entry)
        out["surfaces"][rel] = {"rows": c.rows, "by_function": dict(per_fn)}
        if rel == "hermes_cli/kanban.py":
            out["imported_handlers"] = _imported_handlers(tree, c)
    out["callee_class"] = {k: classify(k) for k in sorted(all_callees)}
    return out


def frozen_map(repo: Path = REPO) -> dict:
    """The checked-in form: no line numbers, so an unrelated edit that shifts lines is not drift."""
    c = census(repo)
    summary: dict = {}
    for cls in sorted(set(c["callee_class"].values())):
        summary[cls] = sorted(k for k, v in c["callee_class"].items() if v == cls)
    return {
        "_doc": ("Generated by tests/hermes_cli/kanban_callsite_census.py; refresh with "
                 "`python -m tests.hermes_cli.kanban_callsite_census --write`. Classes: see that module."),
        "callee_class": c["callee_class"],
        "by_class": summary,
        "imported_handlers": c.get("imported_handlers", {}),
        "surfaces": {rel: s["by_function"] for rel, s in c["surfaces"].items()},
    }


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--write", action="store_true", help=f"rewrite {MAP_PATH.name}")
    ap.add_argument("--lines", action="store_true", help="print every call site with its line number")
    a = ap.parse_args(argv)
    if a.lines:
        c = census()
        for rel, s in c["surfaces"].items():
            for r in s["rows"]:
                cls = c["callee_class"].get(r["callee"], "") if r["kind"] in ("handle", "store") else ""
                print(f"{rel}:{r['line']}\t{r['function']}\t{r['kind']}\t{r['callee']}\t{r.get('mode', '')}\t{cls}")
        return 0
    m = frozen_map()
    text = json.dumps(m, indent=1, sort_keys=True) + "\n"
    if a.write:
        MAP_PATH.write_text(text, encoding="utf-8")
        print(f"wrote {MAP_PATH.relative_to(REPO)}")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
