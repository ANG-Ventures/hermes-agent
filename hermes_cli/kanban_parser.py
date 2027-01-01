"""Argparse tree for ``hermes kanban …`` (``build_parser``).

The subcommand tree is declared as data — one ``_cmd(...)`` record per
subcommand holding its ``add_parser`` kwargs and an ordered tuple of
``add_argument`` specs — and materialised by ``_add_commands``. Order of
records and arguments is the order argparse renders in ``--help``.
"""

from __future__ import annotations

import argparse
import os
import sys

from hermes_cli import kanban_constants as kc
from hermes_cli.kanban_lazy import Module
from hermes_cli.kanban_started_by import FLAG_HELP, NOTICE_HELP

kb = Module("hermes_cli.kanban_db")  # calls only: building the parser must not import the DB stack


def _arg(*flags: str, **kw):
    return (flags, kw)


def _group(*args, **kw):
    """A mutually exclusive group of ``_arg`` specs (``kw`` → ``add_mutually_exclusive_group``)."""
    return ("__group__", {"args": tuple(args), **kw})


def _cmd(name: str, args=(), *, children=None, setup=None, **parser_kw):
    """``children`` = ``(dest, [specs])`` for a nested subparser group;
    ``setup`` = callable(parser) for verbs whose arguments live with their
    implementation module (``clone``, ``base-check``)."""
    return (name, parser_kw, tuple(args), children, setup)


def _records_setup(p: argparse.ArgumentParser) -> None:
    from hermes_cli.kanban_records import setup_parser

    setup_parser(p)


def _comment_archive_setup(p: argparse.ArgumentParser) -> None:
    from hermes_cli.kanban_comment_archive import setup_parser

    setup_parser(p)


def _add_arguments(p: argparse.ArgumentParser, args) -> None:
    for flags, kw in args:
        if flags == "__group__":
            kw = dict(kw)
            specs = kw.pop("args")
            _add_arguments(p.add_mutually_exclusive_group(**kw), specs)
        else:
            p.add_argument(*flags, **kw)


def _add_commands(sub: argparse._SubParsersAction, specs) -> None:
    for name, parser_kw, args, children, setup in specs:
        p = sub.add_parser(name, **parser_kw)
        _add_arguments(p, args)
        if setup is not None:
            setup(p)
        if children:
            dest, child_specs = children
            _add_commands(p.add_subparsers(dest=dest), child_specs)


def _json_flag(**kw):
    return _arg("--json", action="store_true", **kw)


def _switch_boards():
    return _arg("--board", dest="switch_boards", action="extend", nargs="+", default=[], metavar="<slug>",
                help="Only this board (repeatable); default: every Linear board")


def _reason(help: str):
    return _arg("--reason", help=help)


def _nonnegative_int(value: str) -> int:
    """argparse type for retention days: a negative window builds a future cutoff
    that matches every row, so reject it at the CLI boundary before any sweep."""
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("retention days must be >= 0 (0 disables that sweep)")
    return parsed


def _run_state_args(type_help: str):
    return (
        _arg("--state-type", choices=("status", "outcome"), help=f"With --state-name: {type_help}"),
        _arg("--state-name", metavar="VALUE",
             help="With --state-type: keep runs whose column equals this value"),
    )


def _triage_sweep_args(verb: str, Verb: str, noun: str):
    """Shared ``specify`` / ``decompose`` arguments."""
    return (
        _arg("task_id", nargs="?", help=f"Task id to {verb} (required unless --all is given)"),
        _arg("--all", dest="all_triage", action="store_true", help=f"{Verb} every task currently in the triage column"),
        _arg("--tenant", help="When used with --all, restrict the sweep to this tenant"),
        _arg("--author",
             help=f"Author name recorded on the audit comment (default: $HERMES_PROFILE or '{noun}')"),
        _json_flag(help="Emit one JSON object per task on stdout"),
    )


def _bulk_ids(verb: str):
    return _arg("--ids", nargs="+", help=f"Additional task ids to {verb} with the same reason (bulk mode)")


def _clone_setup(p: argparse.ArgumentParser) -> None:
    from hermes_cli.kanban_clone import add_arguments
    add_arguments(p)


def _base_check_setup(p: argparse.ArgumentParser) -> None:
    from hermes_cli.kanban_branch_base import add_arguments
    add_arguments(p)


def _reclaim_setup(p: argparse.ArgumentParser) -> None:
    """``reclaim-workspaces``; its module (``kanban_reclaim``) imports the DB stack, so the flags live here."""
    p.add_argument("--apply", action="store_true",
                   help="Capture, verify and delete (default is a dry run that writes nothing). "
                        "Needs the operator token (KANBAN_OPERATOR_TOKEN).")
    p.add_argument("--dry-run", action="store_true", help="Report only (the default; explicit for scripts).")
    p.add_argument("--limit", type=int, default=None, help="At most N candidate cards.")
    p.add_argument("--min-age-days", type=float, default=2,
                   help="Only cards completed at least N days ago (default 2).")
    p.add_argument("--json", dest="as_json", action="store_true", help="One JSON object per card, then a total.")


def _obligation_setup(p: argparse.ArgumentParser) -> None:
    """``obligation`` sub-verbs (``kanban_work_obligations`` runs them)."""
    sub = p.add_subparsers(dest="obligation_action")
    o = sub.add_parser("open", help="Open a decision row (idempotent per (card, source key))")
    o.add_argument("task_id")
    o.add_argument("--source-key", required=True,
                   help="detached:<run_id> | queue:<repo>#<pr>@<head>#<gen> | blocked:<event id> | "
                        "review:<event id> | holderless:<...>")
    o.add_argument("--created-at", type=int, help="EVENT time (epoch s); default now")
    o.add_argument("--summary")
    o.add_argument("--repo")
    o.add_argument("--pr", type=int)
    o.add_argument("--job-name")
    c = sub.add_parser("claim", help="Operator claim (lease)")
    c.add_argument("obligation_id")
    c.add_argument("--expected-gen", type=int)
    g = sub.add_parser("progress", help="Renew a claimed row's lease")
    g.add_argument("obligation_id")
    g.add_argument("line", nargs="+")
    r = sub.add_parser("resolve", help="Resolve a row")
    r.add_argument("obligation_id")
    r.add_argument("resolution")
    r.add_argument("--expected-gen", type=int)
    rc = sub.add_parser("receipt", help="Record a wake attempt (never changes state)")
    rc.add_argument("obligation_id")
    rc.add_argument("--wake-outcome", required=True)
    b = sub.add_parser("bind", help="Decide (read-only) which row a job queued on a card binds to")
    b.add_argument("task_id")
    b.add_argument("--job-name")
    b.add_argument("--lands", required=True, choices=("yes", "no"),
                   help="declared by the producer: does this job land the PR? The fork never "
                        "parses job text")
    b.add_argument("--repo")
    b.add_argument("--pr", type=int)
    b.add_argument("--obligation", dest="bind_obligation")
    b.add_argument("--worker-owned", action="store_true")
    b.add_argument("--holder-ref")
    e = sub.add_parser("executor", help="A bound job / queue row holds the row (binding persisted once)")
    e.add_argument("obligation_id")
    e.add_argument("--holder-ref", required=True)
    e.add_argument("--rule", default="explicit")
    e.add_argument("--expected-gen", type=int)
    rl = sub.add_parser("release", help="Bound job ended opening no row: back to unclaimed")
    rl.add_argument("obligation_id")
    rl.add_argument("--why", default="")
    rl.add_argument("--expected-gen", type=int)
    s = sub.add_parser("supersede", help="Open successor + resolve superseded in one transaction")
    s.add_argument("obligation_id")
    s.add_argument("--successor-key", required=True)
    s.add_argument("--created-at", type=int)
    s.add_argument("--summary")
    s.add_argument("--repo")
    s.add_argument("--pr", type=int)
    s.add_argument("--job-name")
    s.add_argument("--expected-gen", type=int)
    sub.add_parser("expire", help="Return every expired claim to unclaimed")
    ls = sub.add_parser("list", help="List rows (JSON)")
    ls.add_argument("--card", dest="task_id")
    ls.add_argument("--open", dest="open_only", action="store_true")
    a = sub.add_parser("audit", help="Open rows with clocks; exit 1 when one is past its bound")
    a.add_argument("--card", dest="task_id")


_TOKEN_ON_STDIN = _arg("--operator-token-on-stdin", action="store_true")     # a step of `coordinator move`: the caller's token is its first stdin line
_TASK_ID = _arg("task_id")
_ATTR_FLAGS = [_arg("--host"), *(_arg("--" + name, action="append")
                               for name in ("requires", "reach", "repo", "kind", "scope"))]
_WAIT = _arg("--wait", action="append", metavar="KIND:TARGET",
             help="Additional park condition (repeatable). An ADDED gate: a timed card (--at, --until) wakes only when "
                  "its time has passed AND every --wait is closed. An 'unblock_when:' line in the text is an early "
                  "exit instead: the time OR the predicate, whichever comes first.")
# Operator-Surface S2 (t_cd1bcea4): ONE convention on every lifecycle verb that takes prose /
# structured input / can refuse. Mapping to each verb's historic field is in the handler.
_BODY = _arg("--body", metavar="TEXT", help="The verb's text (comment / summary / reason).")
_BODY_FILE = _arg("--body-file", metavar="PATH",
                  help="Read the text from PATH ('-' = stdin): backticks, $(...), quotes and "
                       "newlines reach the board byte-exact. Exclusive with --body.")
_JSON_IN = _arg("--json", dest="json_input", metavar="JSON|@PATH|-",
                help="Structured input as a JSON object: inline, @PATH, or '-' for stdin.")
_WHY = _arg("--why", action="store_true",
            help="Print what would refuse this call (card state + every input problem) and the "
                 "command that clears it, then exit 0 without acting.")
_TASK_IDS = _arg("task_ids", nargs="+")
_SLUG = _arg("slug")
_TENANT = _arg("--tenant", help="Tenant namespace")
# Tiers sit on the fleet's live scale (store ORDER BY priority DESC): 0 is the default/normal
# pile, ~80 is the ready pile, 100-300 is operator-urgent (measured 2026-10-24 on kanban.db).
# A p0 must sort ABOVE every existing card, so it is 300, not a small ordinal (Prism P1 f02195f23922).
_P_TIERS = {"p0": 300, "p1": 200, "p2": 100, "p3": 0}


def priority_value(text: str) -> int:
    """``--priority`` accepts the signed int the store keeps (higher = first) OR a
    ``p0``..``p3`` tier (p0=300, p1=200, p2=100, p3=0: the fleet's live scale, p0 = highest). An operator who
    types ``--priority p2`` against an int-only flag gets a refusal whose last line is
    the create schema, which never mentions ``--priority`` -- the real cause scrolls off
    (2026-10-24, three refused creates in a row on the vegas-theft board)."""
    t = text.strip().lower()
    if t in _P_TIERS:
        return _P_TIERS[t]
    try:
        return int(t)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{text!r}: want an int (higher = first) or a tier p0..p3 (p0 = highest)")


_PRIORITY = _arg("--priority", type=priority_value, default=0,
                 help="Priority tiebreaker: int (higher = first) or p0..p3 (p0 = highest)")
# Bands (hermes-home config/kanban-priority-bands.json, spec 2026-11-02, Ace Q1 A): a human's bare
# `kanban create` lands at human_default (100 = p2), above every machine minter (those cap at 59 and pass
# --created-by <minter> --priority band(...)). KANBAN_PRIORITY_BANDS=off restores the old default 0.
HUMAN_DEFAULT_PRIORITY = 100
HUMAN_CREATED_BY = "user"


# A cron script, a dispatched worker or a TTY-less script that omits --created-by still records "user";
# the minter-origin class (kb.classify_create_origin) keeps those at 0 so no machine minter lands above 59.
_MINTER_ORIGINS = frozenset({kc.CREATE_ORIGIN_CRON, kc.CREATE_ORIGIN_WORKER, kc.CREATE_ORIGIN_SCRIPT})


def create_default_priority(created_by: str | None, origin: str | None = None) -> int:
    """The priority of a ``create`` with no ``--priority``: 100 for a human (no ``--created-by`` minter id, and
    not a cron/worker/script process), else 0. Kill switch ``KANBAN_PRIORITY_BANDS=off`` -> 0 (read per call)."""
    if (os.environ.get("KANBAN_PRIORITY_BANDS") or "").strip().lower() == "off":
        return 0
    if (created_by or HUMAN_CREATED_BY) != HUMAN_CREATED_BY:
        return 0
    return 0 if (origin or kb.classify_create_origin()) in _MINTER_ORIGINS else HUMAN_DEFAULT_PRIORITY


# Live band (t_febbdb61, ruling:t_febbdb61-live-band-scope): a person's or an operator's create with no
# --priority lands at the median priority of the cards spawned in the last 24 h (floor 100), so filed
# work is not starved under incident minters at 300-410. Machine minters keep the bands above (<= 59).
# KANBAN_LIVE_BAND=off restores the flat human default (100).
LIVE_BAND_WINDOW_S = 86400
_LIVE_BAND_OPERATORS = frozenset({"apollo", "daedalus", "daedalus-opus"})


def live_priority_band(conn, *, now: int | None = None) -> int:
    """Median ``tasks.priority`` over the ``spawned`` events of the last 24 h (one value per spawn, so the band
    follows where the dispatcher's capacity actually went), floor 100."""
    import statistics
    import time
    since = int(time.time() if now is None else now) - LIVE_BAND_WINDOW_S
    rows = conn.execute(
        "SELECT t.priority FROM task_events e JOIN tasks t ON t.id = e.task_id "
        "WHERE e.kind = 'spawned' AND e.created_at >= ?", (since,)).fetchall()
    prios = [int(r[0] or 0) for r in rows]
    return max(HUMAN_DEFAULT_PRIORITY, int(statistics.median(prios))) if prios else HUMAN_DEFAULT_PRIORITY


def live_band_default(conn, author: str | None, origin: str | None = None) -> int | None:
    """The live band for a no-``--priority`` create by a person (``user``, not a cron/worker/script process)
    or a named operator profile (apollo, daedalus, daedalus-opus; never from a cron job), else None."""
    off = ("0", "off", "false", "no")
    if ((os.environ.get("KANBAN_PRIORITY_BANDS") or "").strip().lower() == "off"
            or (os.environ.get("KANBAN_LIVE_BAND") or "").strip().lower() in off):
        return None
    from gateway.session_context import is_cron_session

    # Task-local cron scope outranks process/profile identity, including root's alias.
    if is_cron_session():
        return None
    author = "apollo" if author == "default" else author  # eligibility only; never rewrite the creator
    origin = origin or kb.classify_create_origin()
    if author == HUMAN_CREATED_BY:
        eligible = origin not in _MINTER_ORIGINS
    else:
        eligible = author in _LIVE_BAND_OPERATORS and origin != kc.CREATE_ORIGIN_CRON
    if not eligible:
        return None
    try:
        return live_priority_band(conn)
    except Exception:  # a band read must never fail the create
        return HUMAN_DEFAULT_PRIORITY


_CREATE_PRIORITY = _arg(
    "--priority", type=priority_value, default=None,
    help="Dispatch priority, higher = first: int or tier p0=300 p1=200 p2=100 p3=0. Bands: ace_direct 300, "
         "operator_fix 200, human_default 100, prism_sendback 60, pager_unowned 40, ci_red 30, "
         "ci_housekeeping 0; a minter (--created-by <id>) stays <= 59. Default: 100 for a human, 0 for a "
         "minter (KANBAN_PRIORITY_BANDS=off: 0).")
_RECLAIM_REASON = _reason("Human-readable reason (recorded on the reclaimed event)")
_NOTIFY_TARGET = (
    _arg("--platform", required=True),
    _arg("--chat-id", required=True),
    _arg("--thread-id"),
)
_STEP_HANDOFF = (
    _arg("--summary", help="Structured handoff summary. Falls back to --result if omitted."),
    _arg("--metadata", help="JSON dict of structured facts to store on the latest completed run."),
)
_PIN_SUB_HELP = (
    "Deliberately pin this card to ONE Claude sub (--provider claude-bpx-N / claude-apx-N) "
    "with a non-empty reason, recorded as a 'sub pin:' comment and shown as [PIN ...] in "
    "show/list. Pins provider + model + effort together (--model/--effort). Workers ride the "
    "pool by default; pre-rename aliases (claude-api-proxy, claude-bridge, -fN) and subs not "
    "enabled in the usage registry are refused even with this flag. Sub 0 is a last-resort pin "
    "(only when Ace asks or every other sub is capped). A capped pinned sub WAITS (no profile fallback)."
)
_PIN_SUB = _arg("--pin-sub", dest="pin_sub", metavar="REASON", help=_PIN_SUB_HELP)
_PIN_SUB_FALLBACK = _arg(
    "--pin-sub-fallback", action="store_true", dest="pin_sub_fallback",
    help="With --pin-sub: when the pinned sub is capped/cooling, ride its family pool "
         "(bpx-N -> claude-bpr, apx-N -> claude-apr) instead of waiting.",
)
_FORCE_MODEL = _arg(
    "--force-model", dest="force_model", metavar="REASON",
    help="Pin a model id the lane's live model list does not know (normally refused with the "
         "valid list; incident t_d564a8dd). Requires a non-empty reason, recorded as a comment.",
)
_REQUIRES_UNKNOWN_OK = _arg(
    "--requires-unknown-ok", dest="requires_unknown_ok", metavar="REASON",
    help="Store a body whose requires: line names words the capability map does not define "
         "(normally refused; t_c754f664). The reason is recorded as a requires_unknown_override event.",
)
_STUDIO_PIN_OK = _arg(
    "--studio-pin-ok", dest="studio_pin_ok", metavar="REASON",
    help="Create a card (or edit a body to one) that pins the Studio beside a browser need, or declares "
         "requires: studio-host (normally refused; t_542759ce, t_5ef4be2f). The reason is recorded as a "
         "studio_pin_override event.",
)
_RETIRED_REPO_OK = _arg(
    "--retired-repo-ok", dest="retired_repo_ok", metavar="REASON",
    help="Create a card (or edit a body to one) whose Repo: line names a retired alias in "
         "fleet/repo-registry.json (normally refused; t_40cfe0c3), e.g. a deliberate upstream-fork card. "
         "The reason is recorded as a retired_repo_override event.",
)
_CARD_ORIGIN = (
    _arg("--started-by", dest="started_by", metavar="CLASS[:MESSAGE_ID]", help=FLAG_HELP),
    _arg("--owner-notices", dest="owner_notices", metavar="TEXT", help=NOTICE_HELP),
)
_ALLOW_FLAGSHIP = _arg(
    "--allow-flagship", "--firepower", dest="allow_flagship", metavar="REASON",
    help="Allow an orchestrator-only flagship model for this task. Requires a non-empty "
         "reason, recorded as a task comment. --firepower is an alias.",
)
_ASSIGN_FLAGSHIP = _arg(
    "--allow-flagship", "--firepower", dest="allow_flagship", metavar="REASON",
    help="Required when the new profile's model.default is an orchestrator-only "
         "flagship and the card has no --model pin. Recorded as a "
         "'flagship override:' comment.",
)
_HANDBACK_FLAGS = (
    _arg("--request-changes", dest="request_changes", metavar="REASON",
         help="Required to hand a card in review with an open PR back: records "
              "changes_requested (operator), status ready, assignee = implementer"),
    _arg("--worker-ok", action="store_true", dest="worker_ok",
         help="Allow a worker profile on a no-worker (operator-only) card; "
              "clears the flag and records no_worker_cleared"),
)

_BOARD_SPECS = [
    _cmd("list", [
        _json_flag(),
        _arg("--all", action="store_true", help="Include archived boards too"),
    ], aliases=["ls"], help="List all boards with task counts"),
    _cmd("create", [
        _arg("slug", help="Board slug (kebab-case, e.g. atm10-server)"),
        _arg("--name", help="Human-readable display name (defaults to Title Case of slug)"),
        _arg("--description", help="Optional description"),
        _arg("--icon", help="Optional emoji or single-character icon for the dashboard"),
        _arg("--color", help="Optional hex color (e.g. '#8b5cf6') for the dashboard"),
        _arg("--default-workdir", help="Default workspace path for tasks created on this board"),
    ], aliases=["new"], help="Create a new board"),
    _cmd("rm", [
        _SLUG,
        _arg("--delete", action="store_true",
             help="Hard-delete the board directory instead of archiving it. "
                  "Default is to move it to boards/_archived/ so it's recoverable."),
    ], aliases=["remove", "delete"], help="Archive (default) or delete a board"),
    _cmd("show", aliases=["current"],
         help="Print the board this call is scoped to (--board or the HERMES_KANBAN_DB pin)"),
    _cmd("rename", [_SLUG, _arg("name", help="New display name")],
         help="Change a board's human-readable display name (slug is immutable)"),
    _cmd("set-default-workdir", [
        _SLUG,
        _arg("path", nargs="?", help="Absolute path to use as default workdir. Omit to clear."),
    ], help="Set the default workspace path for tasks on a board"),
    _cmd("export", [
        _arg("slug", help="Board to export"),
        _arg("-o", "--output", help="Archive path (default: ./<slug>.tar.gz)"),
        _arg("--no-attachments", action="store_true", help="Skip attachment files, keeping the archive small"),
        _arg("--include-logs", action="store_true", help="Include per-task worker logs"),
        _json_flag(),
    ], help="Export a board to a portable .tar.gz archive", description=(
        "Package a board's tasks, comments, links, history, and file attachments into one archive "
        "that can be imported on another machine. Claims, worker PIDs, chat subscriptions, and "
        "paths belonging to this machine are stripped. Workspaces are never included — they are "
        "rebuilt on demand."
    )),
    _cmd("import", [
        _arg("archive", help="Path to the .tar.gz archive"),
        _arg("--as", dest="as_slug", help="Slug for the imported board (default: from the archive)"),
        _json_flag(),
    ], help="Import a board archive as a new board", description=(
        "Import a .tar.gz produced by `hermes kanban boards export`. The board always lands as a "
        "NEW board — the slug gains a numeric suffix if it is already taken — so an import can "
        "never overwrite or merge into a board you already have."
    )),
]

_LANE_MODEL_SPECS = [
    _cmd("set", [
        _arg("route", nargs="?", metavar="PROVIDER/MODEL",
             help="Route to pin the lane to, e.g. claude-bpx-19/claude-opus-5. "
                  "May also be given as --provider/--model."),
        _arg("--provider"),
        _arg("--model"),
        _arg("--model-json", help="Unified override object as JSON."),
        _arg("--effort", dest="reasoning_effort"),
        _arg("--ttl", metavar="DURATION",
             help="How long the override lives (30m, 2h, 1d). Required — an "
                  "override without an expiry is just a config edit with extra steps."),
        _reason("Why the lane is being re-routed (shown in show/stats)."),
        _arg("--assignee", help="Restrict the override to one profile. Omit for board-wide."),
        _arg("--firepower", "--allow-flagship", dest="firepower", metavar="REASON",
             help="Required justification when the model is flagship/firepower-only "
                  "(same flagship ban as create/set-model --allow-flagship)."),
        _arg("--pin-sub", dest="pin_sub", metavar="REASON",
             help="Authorize a single-sub lane (claude-bpx-N / claude-apx-N) with a "
                  "reason. Same refusals as set-model --pin-sub (pre-rename "
                  "aliases, subs not enabled in the usage registry); a capped "
                  "pinned lane holds its cards."),
    ], help="Install a lane override that expires on its TTL"),
    _cmd("show", [_json_flag(dest="as_json")], help="Show active lane overrides and their remaining TTL"),
    _cmd("clear", [
        _arg("--assignee", help="Lane to clear. Omit for the board-wide override."),
        _arg("--all", action="store_true", dest="clear_all", help="Clear every lane override on the board."),
    ], help="Remove a lane override before its TTL elapses"),
]

_WORKSPACE_SPECS = [
    _cmd("reset", [
        _arg("task_ids", nargs="*"),
        _arg("--all-stranded", action="store_true", help="Reset every scratch card whose persisted path is gone"),
        _arg("--dry-run", action="store_true"),
        _reason("Recorded on the workspace_reset event"),
    ], help="Clear a stranded scratch card's dead workspace_path so the dispatcher recreates <root>/<board>/<id>"),
]

# Top-level ``hermes kanban <action>`` records, in ``--help`` order.
_SPECS = [
    _cmd("init", help="Create kanban.db if missing (idempotent)"),
    _cmd("boards", children=("boards_action", _BOARD_SPECS),
         help="Manage kanban boards (one board per project / workstream)",
         description=(
             "Boards let you separate unrelated streams of work (projects, repos, domains) into "
             "isolated queues. Each board has its own DB, workspaces directory, and dispatcher "
             "loop — tasks on one board cannot collide with tasks on another. The first board is "
             "'default' and always exists."
         )),
    _cmd("create", [
        *_ATTR_FLAGS,
        _arg("title", help="Task title"),
        _arg("--body", help="Optional opening post"),
        _arg("--body-file", metavar="PATH",
             help="Read the opening post from a file ('-' = stdin), so bodies with embedded "
                  "newlines, backticks, $(...) or flag-like lines survive shell quoting. "
                  "Mutually exclusive with --body."),
        _WHY,
        _arg("--assignee", help="Profile name to assign"),
        _arg("--parent", action="append", default=[], help="Parent task id (repeatable)"),
        _arg("--continues", help="Transfer an inactive card's workspace and origin host"),
        _arg("--workspace-of", dest="workspace_of", metavar="TASK",
             help="Work IN TASK's directory: copies its workspace kind + path, runs where "
                  "TASK ran, and keeps TASK's workspace until this card is done. New cards "
                  "are portable unless a constraint says otherwise; a parent link is not a "
                  "constraint."),
        _arg("--parent-kind", default=kc.DEFAULT_LINK_KIND, choices=sorted(kc.VALID_LINK_KINDS),
             help="Semantics for every --parent edge. 'blocks' (default) holds this "
                  "task until the parents are done; 'derived-from' records that a "
                  "parent discovered/spawned this work without gating it. Neither "
                  "affects where the task runs (use --workspace-of for that)."),
        _arg("--workspace",
             help="scratch | worktree | worktree:<path> | dir:<path> (default: scratch; "
                  "an explicit 'scratch' also opts out of a project-scoped board's project)"),
        _arg("--branch", help="Branch name for worktree tasks, e.g. wt/t6-wire"),
        _arg("--project",
             help="Link to a project (id or slug). Anchors the task's "
                  "worktree under the project's primary repo with a "
                  "deterministic branch. See `hermes project list`."),
        _TENANT,
        _CREATE_PRIORITY,
        _arg("--triage", action="store_true",
             help="Park in triage — a specifier will flesh out the spec and promote to todo"),
        _arg("--idempotency-key",
             help="Dedup key. If a non-archived task with this key exists, "
                  "its id is returned instead of creating a duplicate."),
        _arg("--signature",
             help="Automated minters: the failure's identity minus its per-occurrence sha/epoch. An open card "
                  "for it, or one closed in the last 24 h, is returned instead of minting; after 3 no-code "
                  "closes in a row the mint is refused (mint breaker). Humans are never affected."),
        _arg("--no-signature-reuse", dest="signature_reuse", action="store_false",
             help="With --signature: never hand back an existing card for it (the caller proved this occurrence "
                  "needs a fresh owner, e.g. a regression after the card closed); the breaker still applies and the "
                  "new card keeps the signature."),
        _arg("--max-runtime",
             help="Per-task runtime cap. Accepts seconds (300) or durations (90s, "
                  "30m, 2h, 1d). When exceeded, the dispatcher SIGTERMs (then "
                  "SIGKILLs) the worker and re-queues the task."),
        _arg("--force", "--not-a-duplicate", dest="force_reason", metavar="REASON",
             help="File the card even though the duplicate guard matched: a non-archived "
                  "card with the same title created in the last 24h, or an OPEN card with "
                  "a >=0.6 similar title head or the same 'Momus pass N' + spec. The reason "
                  "is recorded as a near_duplicate_forced event."),
        *_CARD_ORIGIN,
        _REQUIRES_UNKNOWN_OK,
        _STUDIO_PIN_OK,
        _RETIRED_REPO_OK,
        _arg("--until", metavar="TS",
             help="Mint the card parked in 'scheduled' until TS (ISO-8601, epoch, or +<N>[smhd]); "
                  "the dispatcher wakes it then (todo while parents are open). Use this for a "
                  "time-gated card instead of a bare blocks edge."),
        _arg("--i-mean-blocks", action="store_true", dest="i_mean_blocks",
             help="Mint a blocks-edge card whose text reads time-gated ('after 24 h', "
                  "'once ... elapsed') without --until: the parent closing really is the "
                  "gate. Recorded as a time_gate_forced event."),
        _arg("--created-by", default="user", help="Author name recorded on the task (default: user)"),
        _arg("--skill", action="append", default=[], dest="skills",
             help="Skill to force-load into the worker (repeatable). The kanban "
                  "lifecycle is already injected automatically. Example: --skill "
                  "translation --skill github-code-review"),
        _arg("--max-retries", type=int, metavar="N",
             help="Per-task override for the consecutive-failure "
                  f"circuit breaker. Trip on the Nth failure — e.g. --max-retries 1 blocks on the "
                  f"first failure (no retries), --max-retries 3 allows two retries. Omit to use "
                  f"the dispatcher's kanban.failure_limit config (default "
                  f"{kc.DEFAULT_FAILURE_LIMIT})."),
        _arg("--model", dest="model_override",
             help="Pin the worker to this model (passed as -m <model>) without "
                  "changing the profile's configured model. Combine with --provider "
                  "when the model belongs to a different backend than the profile's default."),
        _arg("--provider", dest="provider_override",
             help="Provider the --model belongs to (passed as --provider <name> to "
                  "the worker). Requires --model."),
        _ALLOW_FLAGSHIP,
        _FORCE_MODEL,
        _PIN_SUB,
        _PIN_SUB_FALLBACK,
        _arg("--reasoning", "--effort", dest="reasoning_effort", metavar="LEVEL",
             help="Pin the worker's reasoning effort for this task (none, minimal, "
                  "low, medium, high, xhigh, max, or ultra). 'none' disables "
                  "thinking. Independent of --model; omit to inherit the "
                  "assignee profile default."),
        _arg("--brain", default=None, dest="brain", metavar="LANE",
             help="Per-card harness brain for a foreign-lane worker (cc-worker): "
                  f"{kc.CARD_BRAIN_ALLOWED}. Overrides the profile's "
                  "foreign_lane.brain for this card only; omit to inherit it."),
        _arg("--close-when", metavar="CONDITION", help="merge, manual, or evidence: <observation>"),
        _arg("--completion-contract", metavar="CONTRACT",
             help="local-only (default), OWNER/REPO for publication, or exact GitHub PR URL; required CI gates done."),
        _arg("--goal", action="store_true", dest="goal_mode",
             help="Run the worker in a goal loop: after each turn a judge checks the "
                  "response against the card title/body and, if not done, the worker "
                  "keeps going in the same session until the judge agrees it's "
                  "complete (or the turn budget runs out, which blocks the card for "
                  "review). Best for open-ended cards one shot rarely finishes."),
        _arg("--goal-max-turns", type=int, metavar="N", dest="goal_max_turns",
             help="Turn budget for --goal workers (default 20). Ignored without --goal."),
        _arg("--no-boomerang-wake", action="store_false", default=None, dest="boomerang_wake",
             help="Opt out of the default boomerang subscription."),
        _arg("--boomerang-wake", action="store_true", default=None, dest="boomerang_wake",
             help="Subscription level 'boomerang wake': mechanical wakes on this card are "
                  "handled by a background boomerang child (the calling chat subscribes "
                  "--boomerang-wake). Defaults to kanban.auto_subscribe_boomerang "
                   "for operator creates with a gateway origin or a --session whose home "
                   "has a routable chat."),
        _arg("--initial-status", choices=sorted(kc.VALID_INITIAL_STATUSES), default="running",
             help="Initial card status. Use 'blocked' for cards "
                  "that require immediate human ops (R3 gate) "
                  "to skip the brief running-to-blocked transition."),
        _arg("--session", metavar="SESSION_ID",
             help="Home session to stamp on the card (default: $HERMES_SESSION_ID when set; "
                  "'none' = unstamped). An explicit --session WINS over a --parent's home; "
                  "omitted, the child follows the parent's current home."),
        _arg("--home", metavar="operator",
             help="Home the card on the fleet operator pseudo-session (operator:apollo) that "
                  "any operator-profile session may act on. For cron/script minters with no "
                  "session of their own: create REFUSES a card that would be born unhomed. "
                  "Accepts 'operator' or 'operator:<name>'; exclusive with --session. "
                  "With --created-by <an operator agent on another host> it homes on the live "
                  "operator session instead."),
        _arg("--home-with-parent", action="store_true", default=False, dest="home_with_parent",
             help="Home the child on its --parent's session even when that is ANOTHER session's "
                  "home. Without it a caller with a session keeps a child of a foreign parent in "
                  "its own session (t_d59f722a). No effect inside a worker run or with --session."),
        _arg("--unhomed", action="store_true", default=False,
             help="Mint the card with NO home session on purpose (same as --session none). "
                  "Without it a worker, cron or gateway create that resolves no home is "
                  "refused; the orphan watch infers a home for unhomed cards (t_6281f908)."),
        _json_flag(help="Emit JSON output"),
    ], help="Create a new task"),
    _cmd("swarm", [
        _arg("goal", help="Swarm goal / final outcome"),
        _arg("--worker", action="append", default=[], metavar="PROFILE:TITLE[:SKILL,SKILL]",
             help="Parallel worker card (repeatable)"),
        _arg("--verifier", required=True, help="Verifier profile"),
        _arg("--synthesizer", required=True, help="Synthesizer/writer profile"),
        _TENANT,
        _PRIORITY,
        _arg("--created-by", help="Creator/anchor profile"),
        _arg("--idempotency-key", help="Dedup key for the root card"),
        _arg("--allow-flagship", dest="allow_flagship", metavar="REASON",
             help="Authorize child cards whose assignee profile default is a "
                  "flagship model (logged as a 'flagship override:' comment)"),
        _json_flag(help="Emit JSON output"),
    ], help="Create a Kanban Swarm v1 graph (parallel workers → verifier → synthesizer)"),
    _cmd("list", [
        _arg("--mine", action="store_true", help="Filter by $HERMES_PROFILE as assignee"),
        _arg("--assignee"),
        _arg("--status", choices=sorted(kc.VALID_STATUSES)),
        _arg("--tenant"),
        _arg("--session",
             help="Filter by originating chat/agent session id (set on tasks created from inside an ACP loop)"),
        _arg("--home", "--this-session", action="store_true", dest="home",
             help="Only cards whose home session is this session (== --session $HERMES_SESSION_ID)"),
        _arg("--all", action="store_true", dest="flat_all",
             help="Flat board-wide view (no THIS SESSION / OTHER SESSIONS grouping)"),
        _arg("--archived", action="store_true", help="Include archived tasks"),
        _json_flag(),
        _arg("--sort", choices=sorted(kc.VALID_SORT_ORDERS.keys()),
             help="Sort order for listed tasks (default: priority)"),
        _arg("--workflow-template-id", metavar="ID", help="Restrict to tasks with this workflow_template_id"),
        _arg("--step-key", dest="current_step_key", metavar="KEY",
             help="Restrict to tasks with this current_step_key"),
    ], aliases=["ls"], help="List tasks"),
    _cmd("show", [_TASK_ID, _json_flag(), *_run_state_args("filter listed runs by task_runs column")],
         help="Show a task with comments + events"),
    _cmd("cost", [_TASK_ID],
         help="Read-only: tokens and list-price dollars per run of a card, from the Blackbox records"),
    _cmd("locate", [_TASK_ID],
         help="Print the board holding a card: '<slug>\\t<db_path>' (rc 2 + CARD_NOT_FOUND / "
              "CARD_AMBIGUOUS / BOARD_UNREADABLE on stderr; never guesses)"),
    _cmd("pins", [
        _json_flag(dest="as_json"),
        _arg("--stale-hours", type=float, dest="stale_hours",
             help="Exit 1 when any card pin is at least this old (daily lint)."),
    ], help="List live deliberate sub pins (--pin-sub) on cards and lanes"),
    _cmd("assign", [
        _TASK_ID,
        _arg("profile", help="Profile name (or 'none' to unassign)"),
        *_HANDBACK_FLAGS,
        _ASSIGN_FLAGSHIP,
    ], help="Assign or reassign a task"),
    _cmd("set-model", [
        _arg("task_ids", nargs="*", metavar="task_id",
             help="One or more task ids. Omit when selecting with --where/--all-active. "
                  "The LAST positional is the model."),
        _arg("--model", help="Model id (alternative to the last positional)."),
        _arg("--model-json", help="Unified override object as JSON."),
        _arg("--provider",
             help="Provider the model belongs to (worker is spawned with "
                  "--provider <name>). Cleared together with the model."),
        _arg("--where", nargs="+", metavar="KEY=VALUE",
             help="Select cards by status/assignee instead of naming ids, e.g. "
                  "--where status=running,ready assignee=daedalus-opus. Only "
                  "active (non-done, non-archived) cards are considered."),
        _arg("--all-active", action="store_true", dest="all_active",
             help="Select every active card on the board (excludes done/archived)."),
        _arg("--reclaim", action="store_true",
             help="Release the claim on selected RUNNING cards so the next dispatch respawns "
                  "them on the new route. Without this a running worker keeps its old model "
                  "until it finishes. The running worker is terminated; the next run is a "
                  "FRESH session seeded from the card body + comments + the same workspace, "
                  "so post a checkpoint comment before reclaiming mid-task."),
        _arg("--live", action="store_true",
             help="Switch selected RUNNING workers to the new route/effort at their next loop "
                  "iteration, WITHOUT aborting them: same process, same conversation, same "
                  "workspace. Costs one prompt-cache miss on a model/provider change "
                  "(effort-only is near-free). Cards that are not running just get the "
                  "next-dispatch write. Needs an explicit model and/or --effort (clears are "
                  "refused); cannot be combined with --reclaim."),
        _arg("--allow-flagship", "--firepower", dest="allow_flagship", metavar="REASON",
             help="Allow an orchestrator-only flagship model. Requires a non-empty "
                  "reason, recorded as a task comment. --firepower is an alias."),
        _FORCE_MODEL,
        _PIN_SUB,
        _PIN_SUB_FALLBACK,
        _group(
            _arg("--effort", dest="reasoning_effort", metavar="LEVEL",
                 help="Per-task reasoning effort (worker is spawned with --reasoning <level>). "
                      "'none' is a real level — thinking off. Independent of the model: with "
                      "--effort alone the model override is left untouched, and clearing the "
                      "model never resets the effort."),
            _arg("--clear-effort", action="store_true", dest="clear_effort",
                 help="Clear the per-task reasoning effort — the worker falls back "
                      "to its profile's own agent.reasoning_effort."),
        ),
        _group(
            _arg("--brain", default=None, dest="brain", metavar="LANE",
                 help="Per-card harness brain for a foreign-lane worker (cc-worker): "
                      f"{kc.CARD_BRAIN_ALLOWED}. Card > lane > profile "
                      "foreign_lane.brain; applies on the next dispatch. Independent "
                      "of the model: with --brain alone the model override is left "
                      "untouched."),
            _arg("--clear-brain", action="store_true", dest="clear_brain",
                 help="Clear the per-card brain; the worker uses its profile's "
                      "foreign_lane.brain."),
        ),
    ], help="Set or clear a task's model/provider/effort override (takes effect on the next dispatch)",
       description=(
           "Pin a card's worker to a provider + model + effort. Any route is pinnable; a single "
           "Claude sub (claude-bpx-N/apx-N) additionally needs --pin-sub \"<reason>\". The pin "
           "applies on the next dispatch; no gateway restart. Visible in show/list as [PIN ...] "
           "and in the run's 'spawned' event pool. Docs: website/docs/user-guide/features/kanban.md, "
           "section 'Pinning a kanban card/worker: provider, model, effort'."
       )),
    _cmd("lane-model", children=("lane_action", _LANE_MODEL_SPECS),
         help="Time-boxed board-level model override applied at dispatch to cards without their own override"),
    _cmd("reclaim", [_TASK_ID, _RECLAIM_REASON], help="Release an active worker claim on a running task"),
    _cmd("reassign", [
        _TASK_ID,
        _arg("profile", help="New profile name (or 'none' to unassign)"),
        _arg("--reclaim", action="store_true",
             help="Release any active claim before reassigning (required if task is running)"),
        _RECLAIM_REASON,
        *_HANDBACK_FLAGS,
        _ASSIGN_FLAGSHIP,
    ], help="Reassign a task to a different profile, optionally reclaiming first"),
    _cmd("diagnostics", [
        _arg("--severity", choices=["warning", "error", "critical"],
             help="Only show diagnostics at or above this severity"),
        _arg("--task", help="Only show diagnostics for one task id"),
        _arg("--placement", action="store_true",
             help="Read-only pool placement view: band, streak and projected() per host, "
                  "and the rung take() would pick now (no probe, no streak advance)"),
        _arg("--fleet", action="store_true",
             help="With --placement: the fleet view (alias of `kanban allocation --fleet`)"),
        _json_flag(help="Emit JSON (structured) instead of the default human table"),
    ], aliases=["diag"], help="List active diagnostics on the board named by --board or the DB pin"),
    _cmd("allocation", [
        _arg("task_id", nargs="?", help="One card: its Placement block only"),
        _arg("--fleet", action="store_true",
             help="Per host in ladder order: running/slots/band/pressure and the cards there, "
                  "then held cards by reason code (every board, read-only)"),
        _arg("--gate", metavar="PATH",
             help="Read this load_gate.json instead of <root>/load_gate.json"),
        _json_flag(help="Emit the dict the text is printed from"),
    ], help="Where cards run and why they wait (read-only; no probe)"),
    _cmd("placement-holds", [
        _arg("--clear", metavar="TASK_ID",
             help="End this card's open pause_hold label now (a live hold is re-derived next tick)"),
        _arg("--operator", default=None, help="Who clears it (recorded on the event)"),
        _json_flag(help="Emit the dict the text is printed from"),
    ], help="Fleet-pause holds: every host manifest (live or stale) and every card labelled pause_hold"),
    _cmd("dispatch-pause", [
        _arg("--reason", required=True, help="Why (stored in the marker, shown in `kanban stats`)"),
        _arg("--by", default=None, help="Who pauses (default $USER)"),
    ], help="Dispatcher-only pause: no new card is placed from the next tick; running workers, cron and gateway "
            "turns continue. Undo: `kanban dispatch-resume`"),
    _cmd("dispatch-resume", [], help="Lift `kanban dispatch-pause`: placement resumes on the next dispatcher tick"),
    _cmd("coordinator", children=("coordinator_action", [
        _cmd("status", help="Where the board lives, as this computer knows it (kanban/coordinator.json)"),
        _cmd("move", [
            _arg("--to", required=True, metavar="<ssh destination>|here",
                 help="The new home: an ssh destination, or `here` to bring the board back to this computer"),
            _arg("--remote-cmd", default="hermes", help="The hermes command on the other computer (default: hermes)"),
            _arg("--reach", help="How the old home and --also computers reach the new home by ssh "
                                 "(default: --to; required with `--to here`, or pass --no-route)"),
            _arg("--no-route", action="store_true",
                 help="With `--to here` and no --reach: leave the old home without a route (its board calls are refused)"),
            _arg("--release-running", action="store_true",
                 help="End the runs of cards that are running and put the cards back in their queue (default: refuse)"),
            _arg("--stop-cmd", help="Shell command on the old home before the final copy (a standalone dispatcher's stop). The board's "
                                     "first home must run its gateway again afterwards: it sends the new home the files "
                                     "its dispatcher reads"),
            _arg("--start-cmd", help="Shell command on the new home once it has the board (its dispatcher's start)"),
            _arg("--start-first", action="store_true",
                 help="Run --start-cmd before the first copy instead, with the new home's pointer set to `away`: its "
                      "dispatcher runs before the board closes (the move waits for it) and takes the board within a second or two"),
            _arg("--also", action="append", metavar="<ssh destination>",
                 help="Another computer whose `hermes kanban` calls must follow the board; repeatable"),
        ], help="Planned move of every board database, the attachments and the dispatcher to another computer"),
        _cmd("recover", [
            _arg("--ssh", default="", help="How this computer reaches the new home, for a move that planned no route"),
            _arg("--remote-cmd", default="", help="The hermes command there (default: the move's own)"),
        ], help="End a move that stopped half way (its process died, or a computer did not answer): asks the new "
                "home whether it took the board and points the old home there, or back. `status` says when to run it"),
        _cmd("pack", [_arg("--final", action="store_true"), _arg("--release-running", action="store_true"),
                      _arg("--to-home", default=""), _arg("--to-root", default=""), _arg("--token", default=""),
                      _arg("--reach", default=""),
                      _arg("--remote-cmd", default=""), _arg("--mover", default=""), _TOKEN_ON_STDIN],
             help=argparse.SUPPRESS),
        _cmd("consent", [_arg("--to-home", default=""), _arg("--giver", default=""), _arg("--origin", default=""),
                         _TOKEN_ON_STDIN], help=argparse.SUPPRESS),
        _cmd("fit", [_arg("--token", default="")], help=argparse.SUPPRESS),
        _cmd("files-out", [_TOKEN_ON_STDIN], help=argparse.SUPPRESS),
        _cmd("files-in", [_arg("--token", required=True)], help=argparse.SUPPRESS),
        _cmd("reaches", [_arg("--ssh", required=True), _arg("--remote-cmd", required=True),
                         _arg("--home", required=True)], help=argparse.SUPPRESS),
        _cmd("unpack", [_arg("--token", default=""), _TOKEN_ON_STDIN], help=argparse.SUPPRESS),
        _cmd("settle", [_arg("--token", required=True)], help=argparse.SUPPRESS),
        _cmd("asking", [_arg("--token", required=True)], help=argparse.SUPPRESS),
        _cmd("point", [_arg("--state", required=True, choices=("here", "away")), _arg("--home", default=""),
                       _arg("--ssh", default=""), _arg("--remote-cmd", default=""),
                       _arg("--epoch", type=int, default=0), _arg("--token", default=""),
                       _arg("--origin", default=""), _arg("--not-moved", action="store_true"),
                       _arg("--giver", default=""), _TOKEN_ON_STDIN], help=argparse.SUPPRESS),
        _cmd("serve", help=argparse.SUPPRESS),
        _cmd("serve-piped", help=argparse.SUPPRESS),
        _cmd("serve-tool", help=argparse.SUPPRESS),
        _cmd("serve-reader", help=argparse.SUPPRESS),
    ]), help="The computer the board and its dispatcher live on: `status`, the planned `move`, and `recover`"),
    # rehome (t_808bc8e6)
    _cmd("rehome", [
        _arg("task_id"),
        _arg("--session", required=True, metavar="SESSION_ID",
             help="The session the card belongs to; its origin chat becomes the "
                  "card's home channel (refused when that session has no chat)"),
    ], help="Give a card a home: stamp its home session and subscribe that "
            "session's chat, so its lifecycle lines land there"),
    _cmd("link", [
        _arg("parent_id"), _arg("child_id"),
        _arg("--kind", default=kc.DEFAULT_LINK_KIND, choices=sorted(kc.VALID_LINK_KINDS),
             help="Edge semantics. 'blocks' (default) holds the child until the parent is done. "
                  "'derived-from' records provenance only — the parent discovered/spawned the "
                  "child, which stays independently dispatchable. A DEPLOY must never be gated "
                  "on a DISCOVERY. 'after-merge' holds the child until the parent's recorded PR is "
                  "MERGED, even past a done parent (a parent done with no PR releases it on close): "
                  "use it for a child that is part of the "
                  "parent's close condition, where 'blocks' deadlocks."),
    ], help="Add a parent->child dependency"),
    _cmd("unlink", [_arg("parent_id"), _arg("child_id")], help="Remove a parent->child dependency"),
    _cmd("claim", [
        _TASK_ID,
        _arg("--ttl", type=int, default=kc.DEFAULT_CLAIM_TTL_SECONDS, help="Claim TTL in seconds (default: 900)"),
        _arg("--review", action="store_true", help="Claim a parked review run (human-only boards)"),
    ], help="Atomically claim a ready task (prints resolved workspace path)"),
    _cmd("comment", [
        _TASK_ID,
        _arg("text", nargs="*", help="Comment body (or use --body / --body-file)"),
        _BODY,
        _arg("--body-file", metavar="PATH",
             help="Read the comment body from PATH ('-' = stdin). Use this for "
                  "text with backticks or $(...): the shell never sees it."),
        _arg("--author", help="Author name (default: $HERMES_PROFILE or 'user')"),
        _arg("--grant", metavar="GRANT_ID",
             help="Sign as --author under a scoped signing grant this delegate child was given "
                  "(kanban.sign_grants: on); refused outside its cards, verbs, expiry or session"),
        _arg("--max-len", type=int, help="Trim the stored comment body to this many characters"),
        _arg("--if-latest-release", type=int, metavar="COMMENT_ID",
             help="Append only while COMMENT_ID is still the card's newest release-bearing "
                  "(close-on:) comment, checked in the insert's transaction; else exit 3, nothing written"),
        _WHY,
    ], help="Append a comment"),
    _cmd("attach", [
        _TASK_ID,
        _arg("path", help="Path to the local file to attach"),
        _arg("--content-type", help="MIME type (default: guessed from the file extension)"),
        _arg("--name", help="Stored filename (default: the source file's basename)"),
        _arg("--author", help="uploaded_by label (default: $HERMES_PROFILE or 'user')"),
    ], help="Attach a local file to a task"),
    _cmd("attachments", [_TASK_ID, _json_flag()], help="List a task's attachments"),
    _cmd("attach-rm", [_arg("attachment_id", type=int)], help="Delete an attachment by id"),
    _cmd("complete", [
        _arg("task_ids", nargs="+", help="One or more task ids (only --result applies to all of them)"),
        _arg("--result", help="Result summary"),
        _arg("--summary",
             help="Structured handoff summary for downstream tasks. Falls back to --result if omitted."),
        _BODY, _BODY_FILE,
        _arg("--metadata",
             help='JSON dict of structured facts (e.g. \'{"changed_files": [...], '
                  '"tests_run": 12}\'). Stored on the closing run. Same as --json.'),
        _JSON_IN, _WHY,
        _arg("--force", action="store_true",
             help="Override the live-claim guard: complete a running, claimed task "
                  "even without owning its run (closes the worker's run)."),
        _arg("--dry-run", action="store_true",
             help="Run the close checks (follow-ups, receipt, PR, survivor, ...) and print each refusal, or OK, "
                  "without closing the card or writing to the board or GitHub. Pass the flags of the real close: "
                  "they are checked too. Exit 1 when the close would be refused."),
        _arg("--superseded-by", metavar="CARD|PR|SHA",
             help="Evidence pointer for a card whose premise was already satisfied elsewhere. "
                  "Closes it done with outcome 'superseded'; no --result/--summary required, "
                  "but the pointer must be non-empty (an unnamed supersede is a silent delete "
                  "of the work). A SHA is verified against the card's own PR: every file's "
                  "added lines must be at that SHA or on the default branch, and a pass is "
                  "the survivor evidence (no --survivor-ref needed)."),
        _arg("--external", metavar="URL",
             help="Terminal close for a card whose remaining step is an outside party's (an "
                  "upstream maintainer merge): closes it done with outcome 'external', no "
                  "--result/--summary/receipt/survivor PR required. URL = the upstream PR/issue "
                  "(http/https). Requires --watcher."),
        _arg("--watcher", metavar="ID",
             help="With --external: the watcher that reopens the card when the upstream closes "
                  "unmerged (e.g. the external-card-watch cron id). Recorded on the run and the "
                  "completed event."),
        _arg("--draft-ok", metavar="REASON",
             help="Audited per-card override for the DRAFT-PR refusal: the handoff names a "
                  "draft PR that is intentionally left open (e.g. a CI vehicle for an upstream "  # windows-footgun: ok (string literal, not a call)
                  "PR). --draft-kind says what happens to the PR; a completion_draft_override event "
                  "records the PRs and REASON. An empty REASON is refused."),
        _arg("--draft-kind", choices=("merge_hold", "keep_draft"), default=None,
             help="With --draft-ok: merge_hold (default) sets a ledger hold on the card's own draft PR(s), "
                  "marks them ready so CI and Prism run, and routes the card to review, not done; "
                  "keep_draft (a stacked/pinned PR that must stay draft) closes it done only in the operator form; "
                  "a worker's own draft goes to review with the draft named."),
        _arg("--expect-status", metavar="STATUS",
             help="Compare-and-swap: complete only if the card still has this status when the close is written"),
        _arg("--abandon-routed-pr", metavar="REASON",
             help="Audited override: the card was routed to review on its own PR, that PR is still "
                  "OPEN, and the --survivor-pr/--survivor-ref claim names something else. Without "
                  "this flag such a completion is refused (t_829fce95); with it a "
                  "routed_pr_abandoned event records the PRs and REASON. An empty REASON is refused. "
                  "Also closes a card whose own PR is CLOSED unmerged with a 'CLOSED: "
                  "ABANDONED|REJECTED|THROWAWAY' comment on GitHub (t_2ce83b37)."),
        _arg("--survivor-ref", action="append", metavar="[REPO=]URL#SHA",
             help="Name an external survivor when the implementation lives on a remote, not in "
                  "the workspace. Verified with git ls-remote AND required to name this task: "
                  "the SHA must resolve to a single branch or tag tip whose ref name contains "
                  "the task id. An unverifiable claim, or one on an unrelated-looking ref, "
                  "refuses the completion (see --survivor-unbound). Repeatable: qualify each "
                  "claim as <workspace-relative-repo>=<claim> when more than one recorded "
                  "repository vanished."),
        _arg("--survivor-none", action="store_true",
             help="Record work deployed outside a repository; requires --reason naming an "
                  "existing follow-up card; never authorizes workspace deletion."),
        _reason("Why --survivor-none has no remote ref; include the follow-up card id."),
        _arg("--survivor-pr", action="append", metavar="[REPO=]OWNER/REPO#N",
             help="Name an external survivor by pull request. Verified with the GitHub REST "
                  "API (state OPEN or MERGED) AND required to name this task; an unverifiable "
                  "claim refuses the completion. Naming the task in the PR's head BRANCH binds "
                  "the claim. A match only in the PR title or body is a mention, not a tie to "
                  "this card's work, so it is recorded as an unbound claim (see "
                  "--survivor-unbound) and never becomes standing authority to delete the "
                  "workspace later. Repeatable; same <repo>= qualifier as --survivor-ref."),
        _arg("--survivor-unbound", action="append", nargs="?", const=True, metavar="REPO",
             help="Operator override: accept a --survivor-ref/--survivor-pr that is live but "
                  "does NOT name this task (including one that names it only in a PR title or "
                  "body, which is a mention), for the case where the work really did land on an "
                  "unrelated-looking branch. PER-CLAIM: pass it bare for a single-claim "
                  "completion, or repeat it with the <repo>= qualifier of each claim being "
                  "overridden when there is more than one -- overriding one claim must not "
                  "silently accept the others. The claim is still remote-verified; the override "
                  "and the OS user (resolved from the real uid, not $USER) are recorded on the "
                  "survivor and in the task event log. An unbound claim authorises THIS "
                  "completion only: a later reclamation will not reuse it."),
    ], help="Mark one or more tasks done"),
    _cmd("priority", [
        _TASK_ID,
        _arg("priority", type=int, help="New priority (integer, default 0)"),
    ], help="Set a task's dispatch priority (higher dispatches first among ready cards; ties go "
            "oldest-first). Records a priority_set event with actor + old/new. Same as edit --priority."),
    _cmd("edit", [
        _TASK_ID, *_ATTR_FLAGS,
        _arg("--title", help="Replace the task title"),
        _arg("--body", help="Replace the task body"),
        _arg("--body-file", metavar="PATH",
             help="Read the replacement body from a file ('-' = stdin), so backticks, $(...), "
                  "quotes and newlines survive shell quoting. Mutually exclusive with --body."),
        *_CARD_ORIGIN,
        _REQUIRES_UNKNOWN_OK,
        _STUDIO_PIN_OK,
        _RETIRED_REPO_OK,
        _arg("--priority", type=int, metavar="N",
             help="Set the dispatch priority (higher first); records priority_set."),
        _group(
            _arg("--asap", action="store_const", const=True, dest="asap", default=None,
                 help="Operator-only: send this card to the front of the host door"),
            _arg("--no-asap", action="store_const", const=False, dest="asap",
                 help="Clear this card's explicit urgency"),
        ),
        _arg("--result", help="Backfilled task result text for a done task"),
        *_STEP_HANDOFF,
        _arg("--model", dest="model_override", metavar="MODEL",
             help="Set the per-task model override (passed to the worker as `hermes -m MODEL`). "
                  "Omitting --model leaves the existing override untouched; use --clear-model to remove it."),
        _arg("--clear-model", action="store_true", dest="clear_model",
             help="Clear the per-task model override (revert to the assignee profile default). "
                  "Mutually exclusive with --model."),
        _FORCE_MODEL,
        _arg("--session", metavar="SESSION_ID",
             help="(Re)stamp the card's home session ('none' = unstamped)."),
        _group(
            _arg("--no-worker", action="store_const", const=True, dest="no_worker", default=None,
                 help="Mark the card operator-only: the dispatcher never spawns it and "
                      "assign/reassign refuse worker profiles (even with --operator)"),
            _arg("--worker-ok", action="store_const", const=False, dest="no_worker",
                 help="Clear the no-worker flag"),
        ),
        _group(
            _arg("--boomerang-wake", action="store_const", const=True, dest="boomerang_wake",
                 default=None,
                 help="Set the card's level to 'boomerang wake' (the card column; "
                      "subscription rows are unchanged)"),
            _arg("--no-boomerang-wake", action="store_const", const=False, dest="boomerang_wake",
                 help="Drop the card back to plain wake"),
        ),
        # fork #1614: per-card skill list; fork #1612: needs-input pager opt-out.
        _arg("--skill", action="append", default=[], dest="skills", metavar="NAME",
             help="Append a skill to force-load into the worker (repeatable; "
                  "applies from the next spawn). Records skills_set."),
        _arg("--clear-skills", action="store_true", dest="clear_skills",
             help="Empty the card's skill list (applied before any --skill)."),
        _group(
            _arg("--no-page", action="store_const", const=False, dest="page", default=None,
                 help="Opt the card out of the needs-input pager (no origin-channel "
                      "page when it blocks on a human ruling)"),
            _arg("--page", action="store_const", const=True, dest="page",
                 help="Re-enable the needs-input pager for the card"),
        ),
    ], aliases=["update"],
       help="Edit task fields or recovery fields on an already-completed task, or (re)stamp its home session with --session"),
    _cmd("block", [
        _TASK_ID, _WAIT,
        _arg("reason", nargs="*", help="Reason (also appended as a comment; or --body / --body-file)"),
        _BODY, _BODY_FILE, _WHY,
        _bulk_ids("block"),
        _arg("--kind", choices=sorted(kc.VALID_BLOCK_KINDS),
             help="Typed block reason. 'dependency' waits in todo (auto-promoted when "
                  "parents finish, no human; refused when no parent is open); "
                  "'deferred' parks in scheduled until --until, then wakes to ready "
                  "and pages nobody; 'needs_input'/'capability' go to "
                  "blocked for a human; 'transient' marks a maybe-flaky failure. "
                  "Repeated same-kind re-blocks after unblock route the task to "
                  "triage to break unblock loops. Omit for a generic block."),
        _arg("--until", metavar="TS",
             help="Wake time for --kind deferred: +<N>[smhd] (e.g. +6h), epoch seconds, "
                  "or ISO-8601 (naive = local time). The dispatcher returns the card "
                  "to ready on its first tick at/after TS."),
    ], help="Mark one or more tasks blocked"),
    _cmd("budget", [
        _arg("--board", dest="budget_board", help="Report a single board instead of every board."),
        _json_flag(help="Emit machine-readable JSON"),
    ], help="Report per-board 24h worker spend against kanban.budget.usd_per_24h"),
    _cmd("waits", [
        _arg("parts", nargs="*"), _arg("--check", action="store_true"), _arg("--on"), _arg("--reason"),
    ], help="CARD | open CARD KIND:TARGET [--on ACTOR] | close ID --reason TEXT | --check"),
    _cmd("attr", [_arg("parts", nargs="+")], help="CARD | set/rm CARD NAME VALUE"),
    _cmd("schedule", [
        _TASK_ID, _WAIT,
        _arg("reason", nargs="*", help="Reason/timing note (also appended as a comment)"),
        _bulk_ids("schedule"),
        _group(
            # Upstream's spelling (--until) of the fork's one timed park: one wake field, one waker.
            _arg("--at", "--until", dest="at", metavar="TS",
                 help="Timed wake: epoch seconds or ISO-8601 (naive = local time). The "
                      "dispatcher returns the card to ready on its first tick at/after TS. "
                      "Works on an already-scheduled card."),
            _arg("--now", action="store_true",
                 help="Timed wake at now: the dispatcher returns the card to ready on its next tick"),
        ),
    ], help="Park one or more tasks in Scheduled (waiting on time, not human input)"),
    _cmd("unblock", [
        _reason("Optional reason/note — recorded as a comment before unblocking. Quote multi-word reasons."),
        _arg("--expect-block-event", type=int, metavar="EVENT_ID",
             help="Compare-and-swap: unblock only if the card is still blocked by this latest 'blocked' event id"),
        _arg("--expect-last-comment", type=int, metavar="COMMENT_ID",
             help="Compare-and-swap: unblock only if this is still the card's latest comment id (0 = none)"),
        _arg("--expect-waits", metavar="WAIT_IDS",
             help="Compare-and-swap: unblock only if these comma-separated ids are the card's open park waits ('' = none)"),
        _arg("--start-beside", type=int, metavar="RUN_ID",
             help="Answer the block that asks about this run, which its host cannot prove dead: the card's next run "
                  "starts without that proof. Refused when the card is not blocked with that question"),
        _TASK_IDS,
    ], help="Return blocked/scheduled tasks to ready, or todo while parents remain open"),
    _cmd("workspace", children=("workspace_action", _WORKSPACE_SPECS),
         help="Workspace maintenance (recover scratch cards stranded by mount loss)"),
    _cmd("requeue", [_TASK_ID, _arg("reason", nargs="+", help="Required operator reason"),
                     _arg("--drop-origin", action="store_true", help="Start fresh; leave remote files behind")],
         help="Explicitly retry a READY card held by the respawn guard"),
    _cmd("reopen", [
        _TASK_ID,
        _arg("reason", nargs="+", help="Required audit-trail reason (recorded on the task_events row)"),
        _arg("--to", dest="to_status", choices=("ready", "todo", "review"), default="ready",
             help="Status to return the task to (default: ready; review = done-with-open-PR, "
                  "owned by kanban.review_assignee)"),
        _json_flag(help="Emit machine-readable JSON result"),
    ], help="Void a FALSE completion on a done task and requeue it "
            "(recovery path when a non-owner wrote a terminal result)"),
    _cmd("request-review", [
        _TASK_ID,
        _arg("--summary", help="What was implemented and how it was verified — shown to the reviewer."),
        _arg("--reviewer",
             help="Reviewer profile (or the explicit sentinel 'human' / 'human:<name>'); "
                  "reassigns the task before review dispatch. Defaults to config "
                  "kanban.review_assignee. A reviewer that is neither an installed profile "
                  "nor 'human' is refused."),
        _arg("--allow-same-actor", action="store_true",
             help="Permit the implementer to review their own work (normally refused). "
                  "Recorded on the review_requested event."),
        _BODY, _BODY_FILE,
        _arg("--metadata", help="JSON object with structured reviewer handoff facts. Same as --json."),
        _JSON_IN, _WHY,
        _arg("--force", action="store_true",
             help="Override the live-claim guard: move a running, claimed "
                  "task to review even without owning its run (clears the worker's claim)."),
    ], help="Move a task to 'review' (implementation done, awaiting review) — NOT a block"),
    _cmd("request-changes", [
        _TASK_ID,
        _arg("reason", nargs="*",
             help="Concrete changes required (or --body / --body-file)"),
        _BODY, _BODY_FILE,
        _arg("--finding", action="append", default=[], metavar="TEXT",
             help="One finding (repeatable). Builds the review_coverage JSON: findings=count, "
                  "items, head_sha from the card's routed PR, review_minutes from the review "
                  "run, batch_id. No hand-written JSON."),
        _arg("--lens", action="append", default=[], metavar="NAME=STATE",
             help="Lens state for the built record (repeatable): contract=done, "
                  "mutation='n/a: docs only', or all=done for every lens not named."),
        _arg("--coverage",
             help="Review coverage JSON; records a run-attributed comment before transition (human CLI). "
                  "Same as --json (@PATH and '-' too); with --finding its keys override the built ones."),
        _JSON_IN, _WHY,
        _arg("--operator-kind", dest="operator_kind", choices=list(kc.OPERATOR_KINDS), default=None,
             help="With --operator: who sent it back, recorded on the changes_requested event "
                  "(default human; automation passes machine so landing gates never treat it as a "
                  "human CHANGES REQUESTED)"),
        _arg("--merge-main", dest="merge_main", action="store_true",
             help="The change asked for is a merge of main: a handback whose only new commit is that "
                  "merge goes to review instead of bouncing as merge_only"),
        _arg("--answer-ok", dest="answer_ok", action="store_true",
             help="An answer with no code change is enough: a handback with no new commit goes to review "
                  "when the worker commented on the card after this send-back"),
        # ``--operator "<who: why>"`` comes from the home-guard loop in build_parser;
        # on request-changes it is also the operator send-back (coverage waived).
    ], help="Reviewer verdict: return the active review run to its implementer"),
    _cmd("sendback", [
        _TASK_ID,
        _arg("--payload", required=True,
             help="The Forge L0 section 2.4 sendback row as a JSON object (source, reason, summary, evidence, ...)"),
    ], help="Producer verb: return a PR defect (CI red, Prism, lander, conflict, revert) to the card's implementer"),
    _cmd("reopen-review", [
        _TASK_IDS,
        _reason("Optional reason/note — recorded as a comment before reopening. Quote multi-word reasons."),
    ], help="Retired: claim review and request-changes with a full coverage comment "
            "instead (operators: request-changes --operator \"<who: why>\")"),
    _cmd("promote", [
        _TASK_ID,
        _arg("reason", nargs="*", help="Audit-trail reason (recorded on the task_events row)"),
        _bulk_ids("promote"),
        _arg("--dry-run", action="store_true", help="Validate the promotion without mutating state"),
        _json_flag(help="Emit machine-readable JSON result"),
    ], help="Manually move one or more todo/blocked tasks to ready (recovery path)"),
    _cmd("triage-resolve", [
        _TASK_ID,
        _arg("--to", required=True, choices=list(kc.TRIAGE_RESOLVE_TARGETS),
             help="Where the card goes. 'todo' re-queues it through normal parent "
                  "gating; 'done'/'archived' close it. 'ready' is deliberately not "
                  "offered — jumping the queue re-arms the unblock loop."),
        _arg("--reason", required=True,
             help="Why (required). Recorded on the triage_resolved event and as a "
                  "comment — this is the human-in-the-loop decision the escalation asked for."),
        _json_flag(help="Emit machine-readable JSON result"),
    ], help="Resolve a triage card with an explicit human decision "
            "(the supported exit from the unblock-loop escalation)"),
    _cmd("archive", [
        _arg("task_ids", nargs="*", help="Task ids to archive (default mode)"),
        _arg("--rm", dest="purge_ids", nargs="+",
             help="Permanently delete already-archived task ids from the board"),
        _arg("--reparent", metavar="CARD",
             help="Cards waiting on an archived card wait on this open card instead"),
        _arg("--release-children", action="store_true",
             help="Let cards waiting on an archived card stop waiting for it (they may dispatch at once)"),
    ], help="Archive one or more tasks (refused while an open card waits on one, unless "
            "--reparent or --release-children)"),
    _cmd("tail", [_TASK_ID, _arg("--interval", type=float, default=1.0)], help="Follow a task's event stream"),
    _cmd("dispatch", [
        _arg("--dry-run", action="store_true", help="Don't actually spawn processes; just print what would happen"),
        _arg("--max", type=int,
             help="Spawn at most N MORE workers this call (additive; not a running-count "
                  "ceiling). Intersects the host load gate (kanban.dispatch_load_gate), never raises it"),
        _arg("--max-running", type=int,
             help="Running-count ceiling for this board: spawn nothing once N are running "
                  "(default: kanban.max_spawn)"),
        _arg("--ignore-load-gate", action="store_true",
             help="Bypass kanban.dispatch_load_gate for this call. Prints the admission verdict "
                  "and records a load_gate_override event on every card it spawns"),
        _arg("--failure-limit", type=int, default=kc.DEFAULT_FAILURE_LIMIT,
             help=f"Auto-block a task after this many consecutive non-success attempts "
                  f"(spawn_failed, timed_out, or crashed; default: {kc.DEFAULT_FAILURE_LIMIT})"),
        _json_flag(),
    ], help="One dispatcher pass: reclaim stale, promote ready, spawn workers"),
    _cmd("admit", [
        _TASK_ID,
        _arg("--host", required=True,
             help="The ONE host to spawn this card on (must be in the card's eligible set), or 'any': the "
                  "allocator picks among the card's eligible pool hosts in one ask, every admission gate kept"),
        _arg("--reason", required=True,
             help="Why (required; quote the ruling). Recorded on the admission_override event"),
        _arg("--studio-loop", dest="studio_loop", action="store_true",
             help="Only for a card that needs the Studio: start it although its agent loop runs there and the "
                  "agent start line (studio_load) holds. No other hold is overridden (a recording, a pause). "
                  "Recorded on the event"),
    ], help="Operator-only: spawn ONE ready card on ONE host now, skipping the load gate "
            "and the host admission band (never the measured-danger floor or eligibility). While the agent start "
            "line holds, only a card whose agent loop runs on a pool host starts. "
            "Needs KANBAN_OPERATOR_TOKEN; kill switch kanban.admin_admit.enabled"),
    _cmd("studio-override", [
        _TASK_ID,
        _arg("--capability", required=True,
             help="The ONE Studio-only capability the hold names (from its studio_default_deny:<cap> wait reason)"),
        _arg("--why", required=True, help="Why this card truly needs the Mac Studio (at least 3 words)"),
        _arg("--need", choices=("signed-in-identity", "public-page", "lan-reach", "ssh", "gmail", "other"),
             help="Required with --capability browser-session: what the card needs. Only signed-in-identity (and "
                  "other, recorded) is accepted; the rest are refused with the capability to use instead"),
        _arg("--elsewhere", help="Gap capability (t_9d619fbb): which pool host would run it and what must be installed "
                                 "or moved there (20+ characters, names the host)"),
        _arg("--why-not-now", dest="why_not_now", help="Gap capability: why it cannot run there right now (20+ chars)"),
        _arg("--effort", choices=("hours", "days"), help="Gap capability: estimate to set it up on a pool host. hours "
                                                        "needs --fix-card and covers one run; days is recorded"),
        _arg("--fix-card", dest="fix_card", help="Gap capability: the OPEN card that sets it up on a pool host"),
        _group(
            _arg("--once", action="store_true", help="One run only (default): the next spawn uses it up"),
            _arg("--until", metavar="TIME", help="Hold until TIME (ISO-8601, epoch, or +N[smhd])"),
        ),
    ], help="Operator-only (t_062a5948): let ONE card held by Studio default-deny start on the Mac Studio for a "
            "named capability. Writes a studio_override event and a capability-gap ledger line. "
            "Needs KANBAN_OPERATOR_TOKEN"),
    _cmd("daemon", [
        _arg("--interval", type=float, default=60.0, help="Seconds between dispatch ticks (default: 60)"),
        _arg("--max", type=int, help="Cap number of spawns per tick"),
        _arg("--failure-limit", type=int, default=kc.DEFAULT_FAILURE_LIMIT),
        _arg("--pidfile", help="Write the daemon's PID to this file on start"),
        _arg("--verbose", "-v", action="store_true", help="Log each tick's outcome to stdout"),
        # Escape hatch for hosts that truly cannot run the gateway; hidden from
        # --help so nobody casually keeps the double-dispatcher pattern alive.
        _arg("--force", action="store_true", help=argparse.SUPPRESS),
    ], help="DEPRECATED — dispatcher now runs in the gateway. Use `hermes gateway start`."),
    _cmd("watch", [
        _arg("--assignee", help="Only show events for tasks assigned to this profile"),
        _arg("--tenant", help="Only show events from tasks in this tenant"),
        _arg("--kinds",
             help="Comma-separated event kinds to include (e.g. 'completed,blocked,gave_up,crashed,timed_out')"),
        _arg("--interval", type=float, default=0.5, help="Poll interval in seconds (default: 0.5)"),
    ], help="Live-stream task_events to the terminal (Ctrl+C to exit)"),
    _cmd("stats", [_json_flag()], help="Per-status + per-assignee counts + oldest-ready age"),
    _cmd("linear-sync", [_arg("--rebuild", action="store_true", help="Run the inbound poll from cursor zero"),
                         _arg("--dry-run", action="store_true",
                              help="No request, no local change: print what a real run would send and refuse"),
                         _arg("--checkpoint-bootstrap", action="store_true",
                              help="Opt-in recovery checkpoint of an existing enrollment, or recertify a version 1 witness: "
                                   "one provider read, exact comparison with the local source, then the witness is "
                                   "published or stays pending. Never polls or flushes: run an ordinary linear-sync "
                                   "first so no local change is pending"),
                         _arg("--attribution-upgrade", action="store_true",
                              help="Board with comment_attribution approved: add each confirmed included comment's "
                                   "stored author label and created_at to its existing exact Linear index entry. "
                                   "Explicit and idempotent: no comment is created, no issue text is written, no "
                                   "entry is overwritten; each write is confirmed by a scoped read-back")],
         help="Linear backend: one inbound poll, then flush every card with unconfirmed revisions (exit 3: pending)"),
    _cmd("linear-watch", [], help="Linear backend: long-running owner-side doorbell; starts a board's linear-sync "
         "seconds after a local write or a change in Linear (one instance; exit 0: no Linear board; exit 2: no login)"),
    _cmd("linear-off", [_switch_boards()],
         help="Operator-only: switch Linear off, for every board (a kill file, at once) or for the ones named, and put them "
              "back on SQLite only. The board's own state stands, nothing is deleted in Linear, config.yaml is not written. "
              "Needs KANBAN_OPERATOR_TOKEN (exit 3: off, but a board's Linear tables are still in place; run it again)"),
    _cmd("linear-on", [_switch_boards()],
         help="Operator-only: the way back of linear-off; the next linear-sync enrols each board over the issues it has "
              "(exit 2: a board stays off, said why)"),
    _cmd("linear-status", [_json_flag()],
         help="Linear backend: per board on or off, cards pending and held, the last confirmed checkpoint; whether the kill "
              "file is there. Local and read-only"),
    _cmd("linear-unenrol", [
        _arg("--name", action="append", default=[], metavar="KIND:KEY|CARD",
             help="Let this unconfirmed revision or conflict go (a card id, or a raw <kind>:<key>); repeatable"),
    ], help="Linear backend: one inbound poll, then roll the board back to SQLite only (exit 2: refused, held cards "
            "printed)"),
    _cmd("linear-release", [
        _arg("task_id", metavar="CARD"),
        _arg("--stands", required=True, choices=("agent", "person"),
             help="Whose text stands: agent (sent over Linear's on the next flush) or person (Linear's applied here)"),
    ], help="Linear backend: clear a card's recorded conflict once its Linear text reads stable (exit 2: refused)"),
    _cmd("linear-secrets", [_json_flag()],
         help="Linear backend: list every text of the migration set held back as a secret (card, field, pattern rules, "
              "classes of known secret values, length, released, refused or masked, releasable or not), never the text. Local "
              "and read-only; the board need not be enrolled"),
    _cmd("linear-release-secret", [
        _arg("task_id", metavar="CARD"),
        _arg("--field", required=True, metavar="title|body|comment:<id>|author:<id>",
             help="The one text to release, as linear-secrets names it"),
        _arg("--reason", required=True, help="Why it is no secret (at least 20 characters); kept with the release"),
    ], help="Operator-only: release ONE text the secret redactor refuses by mistake, for its exact current bytes (an edit "
            "voids it). A text holding a value a secret store knows is refused. Needs KANBAN_OPERATOR_TOKEN"),
    _cmd("records", setup=_records_setup, help="Typed card records: link a PR to its card (config records.<name>)"),
    _cmd("comment-archive", setup=_comment_archive_setup,
         help="Linear backend: move the comments of old closed cards to kanban-archive.db (those Linear holds only on a "
              "checkpoint_as_of board), or restore them"),
    _cmd("session-closeout", [
        _arg("session_ids", nargs="+", metavar="SESSION_ID",
             help="Session id(s) whose cards (tasks.session_id) are closed out; pass every id of the chat lineage"),
        _arg("--out", metavar="PATH", help="Write the markdown here (e.g. plans/closeouts/<date>_<name>.md)"),
        _arg("--vault-out", metavar="PATH", help="Also write it into the Obsidian vault (e.g. <vault>/AI/Closeouts/x.md)"),
        _arg("--vault", metavar="DIR", help="Vault root used to check that vault doc paths named by cards exist"),
        _arg("--root", metavar="DIR", help="Fleet root holding kanban.db, state.db, blackbox/ (default: kanban home)"),
        _arg("--no-network", action="store_true", help="Skip GitHub PR state reads (states print UNREAD)"),
        _arg("--check", action="store_true", help="Exit 1 when any ang-closeout gate FAILs"),
        _json_flag(help="Print the machine summary (counts, cards_listed, gates, open, cost) as JSON"),
    ], help="Render one Obsidian-ready closeout for a session's cards: accounting, waves, rulings, "
            "open remainder, cost, incidents, docs, ang-closeout gates (read-only)"),
    _cmd("session-orchestrator", [
        _arg("so_action", choices=("set", "show", "clear"), help="set / show / clear the setting"),
        _arg("orchestrator", nargs="?", help="set: the orchestrator's session id"),
        _arg("--session", help="The session the setting is for (default: this session)"),
    ], help="A session with an orchestrator setting must name the home of every card it creates "
            "(create without --session/--home is refused)"),
    _cmd("home-index", [
        _arg("--check", action="store_true", help="Report drift only; exit 1 when drift >= 1"),
        _json_flag(),
    ], help="Rebuild (default) or --check the cross-board home-card index from every board; "
            "prints drift (missing/extra/stale rows)"),
    _cmd("notify-subscribe", [
        _TASK_ID,
        *_NOTIFY_TARGET,
        _arg("--user-id"),
        _arg("--user-id-alt"),
        _arg("--chat-type", choices=("dm", "group", "channel", "thread"),
             help="Originating source chat_type, recorded so the active-wake delivery "
                  "modes resolve the operator's real session. Omit to leave an "
                  "existing sub unchanged (new subs default to 'dm')."),
        _arg("--parent-chat-id",
             help="Parent channel ID for a thread or forum post, used for multiplex profile routing."),
        _arg("--guild-id",
             help="Discord guild ID, used for multiplex profile routing."),
        _arg("--notifier-profile",
             help="Profile gateway that owns/delivers this subscription (default: active profile)"),
        # choices: single source of truth shared with the DB/watcher enum.
        _arg("--delivery-mode", choices=(*kc.NOTIFY_DELIVERY_MODES, *kc.BOOMERANG_REQUEST_MODES),
             help="How the kanban-notifier reacts to terminal events for this "
                  "subscription: 'notify' (passive message only; default), "
                  "'notify+wake' (message AND wake the destination gateway agent so "
                  "it reads the full board context and replies in its own voice), "
                  "'wake' (wake the agent only, no passive message), or the boomerang "
                  "wake level 'notify+boomerang' / 'boomerang' (stored as notify+wake / wake "
                  "and sets the card's boomerang_wake once this chat holds the wake). Omit to leave an existing subscription's "
                  "mode unchanged (new subs default to 'notify')."),
        _arg("--wake", action="store_true",
             help="Shorthand for --delivery-mode notify+wake. One waker per card: "
                  "when another chat holds the wake this sub is stored notify "
                  "(use --takeover to move it)."),
        _arg("--boomerang-wake", action="store_true", dest="boomerang_wake",
             help="Shorthand for --delivery-mode notify+boomerang (boomerang wake level)."),
        _arg("--takeover", action="store_true",
             help="Move the card's wake to this chat; the old waker drops to notify."),
        _arg("--also", action="store_true",
             help="Add this chat even when another live chat already subscribes to "
                  "the card. Default: one subscriber chat per card and platform; a "
                  "live owner is kept and a dead (24 h idle) one is replaced."),
    ], help="Subscribe a gateway source to a task's terminal events (used by /kanban subscribe in the gateway adapter)"),
    _cmd("notify-list", [_arg("task_id", nargs="?"), _json_flag()],
         help="List notification subscriptions (optionally for a single task)"),
    _cmd("notify-status", [_json_flag()],
         help="Show the wake gate: wake or notify (host load / lane headroom)"),
    _cmd("notify-unsubscribe", [_TASK_ID, *_NOTIFY_TARGET], help="Remove a gateway subscription from a task"),
    _cmd("notify-repair", [
        _arg("--dry-run", action="store_true", help="Report what would change without writing"),
        _arg("--all-boards", action="store_true",
             help="Sweep every board DB (default + boards/*/kanban.db), not just the active board"),
        _arg("--dedupe", action="store_true",
             help="Instead of the identity backfill: list cards with more than one "
                  "subscription per platform, keep the card's home-session chat "
                  "(else the oldest), drop the rest. Dry-run unless --apply."),
        _arg("--apply", action="store_true",
             help="With --dedupe: delete the extra subscriptions."),
        _json_flag(),
    ], help="Backfill missing key identity on legacy notify subscriptions", description=(
        "Repairs legacy notify-sub rows missing user_id, user_id_alt, or scope_id. Without the "
        "same identity fields as the creator, the wake injector can rebuild a SECOND session key "
        "for the same chat — one no human can send to, which therefore never receives the "
        "/reasoning or /model overrides the user set. The complete creator identity is read from "
        "the gateway routing index: a row is repaired only when exactly ONE routing identity "
        "exists for that chat, so the participant and workspace scope are unambiguous. A chat "
        "with no per-user session (cron / CLI / home-channel origins, which are legitimately "
        "user-less) is left alone — an identity is never invented. Idempotent and fill-a-hole "
        "only: existing identity fields are never re-pointed."
    )),
    _cmd("log", [_TASK_ID, _arg("--tail", type=int, help="Only print the last N bytes")],
         help="Print the worker log for a task (from <kanban-root>/kanban/logs/)"),
    _cmd("runs", [_TASK_ID, _json_flag(), *_run_state_args("filter runs by task_runs column")],
         help="Show attempt history for a task (one row per run: profile, outcome, elapsed, summary)"),
    _cmd("heartbeat", [
        _TASK_ID,
        _arg("--note", help="Optional short note attached to the heartbeat event"),
    ], help="Emit a heartbeat event for a running task (worker liveness signal)"),
    _cmd("resource", children=("resource_action", [
        _cmd("add", [
            _TASK_ID,
            _arg("--kind", required=True, choices=("vm", "container", "compose", "gpu-resident"),
                 help="vm = libvirt domain; container = docker container; compose = compose project; "
                      "gpu-resident = systemd unit (prefix user: for a --user unit)"),
            _arg("--id", dest="resource_id", required=True, help="Domain / container / project / unit name"),
            _arg("--host", required=True, help="SSH alias of the host it runs on (local = this host)"),
            _arg("--run", dest="run_id", type=int, help="Run id (default: the card's current run)"),
            _json_flag(),
        ], help="Record a resource this card's run started (stopped when the card finishes)"),
        _cmd("list", [_TASK_ID, _json_flag()], help="Resources recorded on every run of a card"),
        _cmd("check", [_TASK_ID, _json_flag()],
             help="Exit 1 if a recorded resource is neither stopped nor kept (closeout gate)"),
        _cmd("mark", [
            _TASK_ID,
            _arg("--kind", required=True), _arg("--id", dest="resource_id", required=True),
            _arg("--host", required=True), _arg("--state", required=True, choices=("stopped", "kept")),
            _arg("--reason", required=True),
        ], help="Operator override after a manual stop (or a keep decided after the fact)"),
        _cmd("release", [_arg("--dry-run", action="store_true"), _json_flag()],
             help="Run the finished-card stop sweep now (the dispatcher runs it every tick)"),
    ]), help="Resources (VM / container / GPU unit) bound to a card's lifetime"),
    _cmd("assignees", [_json_flag()],
         help="List known profiles + per-profile task counts (union of ~/.hermes/profiles/ and current assignees on the board)"),
    _cmd("context", [_TASK_ID],
         help="Print the full context a worker sees for a task (title + body + parent results + comments)."),
    _cmd("specify", _triage_sweep_args("specify", "Specify", "specifier"),
         help="Flesh out a triage-column task into a concrete spec (title + "
              "body) and promote it to todo. Uses the auxiliary LLM "
              "configured under auxiliary.triage_specifier."),
    _cmd("decompose", _triage_sweep_args("decompose", "Decompose", "decomposer"),
         help="Decompose a triage-column task into a graph of child tasks "
              "routed to specialist profiles by description. Falls back "
              "to specify-style single-task promotion when the task "
              "doesn't benefit from fan-out. Uses auxiliary.kanban_decomposer."),
    _cmd("gc", [
        _arg("--event-retention-days", type=_nonnegative_int, default=30,
             help="Delete task_events older than N days for terminal tasks (default: 30; 0 disables)"),
        _arg("--log-retention-days", type=_nonnegative_int, default=30,
             help="Delete worker log files older than N days (default: 30; 0 disables)"),
        _arg("--done-retention-days", type=int, default=3,
             help="Also remove workspaces of DONE tasks finished at least N days ago; same "
                  "survivor/liveness/audit gates as archived (default: 3; negative disables)"),
        _arg("--dry-run", action="store_true",
             help="List the workspaces gc would try to remove; delete nothing"),
    ], help="Garbage-collect archived-task workspaces, old events, and old logs"),
    _cmd("reclaim-workspaces", setup=_reclaim_setup,
         help="Capture, verify and delete the held workspaces of done cards (dry run unless --apply)"),
    _cmd("clone", setup=_clone_setup,
         help="git clone that borrows objects from a shared fleet mirror",
         description=(
             "Clone a repo into a kanban workspace. For ANG-Ventures/* and Kyzcreig/* GitHub "
             "URLs the clone uses --reference-if-able against a bare mirror under "
             "<hermes root>/mirrors/, created lazily, so the checkout stores only objects the "
             "mirror lacks. A local-path source is cloned with --no-local (never hard-linked), "
             "borrowing from its origin's mirror when that is a fleet repo. Other URLs are "
             "cloned normally. Common git-clone options (-q, -b, --depth, --filter, "
             "--no-checkout, --single-branch, --no-tags, --origin, ...) are forwarded. A fleet repo "
             "clone fetches one branch (-b, else the default; plus the default branch with -b): get another "
             "with `git fetch origin <branch>`, or every branch with --no-single-branch."
         )),
    _cmd("base-check", setup=_base_check_setup,
         help="fail if a worker branch sits on a stale/foreign base (run before push/handback)",
         description=(
             "Fetch the checkout's remote trunk and fail (exit 1) when the branch does not merge "
             "cleanly, carries commits the card did not author, changes files outside the card's "
             "declared scope, or is more than --max-behind commits behind. Prints the re-port "
             "remediation."
         )),
    _cmd("obligation", setup=_obligation_setup,
         help="Durable work obligations: open/claim/progress/resolve decision rows on a card",
         description="See docs/kanban-obligations.md for verbs, JSON shapes and exit codes."),
    _cmd("home-lint", [
        _arg("--backfill", action="store_true", help="Stamp each homeless open card 'unhomed' + comment"),
        _arg("--dry-run", action="store_true", help="With --backfill: list what would be stamped"),
        _json_flag(),
        _arg("--open-prs", action="store_true",
             help="List done cards (last 7 days) whose result names a still-OPEN GitHub PR (exit 1 when any)"),
    ], help="Report open cards with no home session (exit 1); --backfill stamps them 'unhomed'"),
    _cmd("repair", [
        _json_flag(help="Emit the repair report as JSON"),
        _arg("--reclassify-quota-crashes", action="store_true",
             help="Reclassify recorded quota crashes without counting task failures"),
        _arg("--dry-run", action="store_true",
             help="Report quota repairs without writes or schema migration"),
    ], help="Check kanban.db integrity and auto-repair index-only corruption",
       description=(
           "Runs PRAGMA integrity_check on the board's DB and reports the result. When the "
           "failure consists only of index-scoped errors ('wrong # of entries in index <name>' / "
           "'row N missing from index <name>'), the corrupt file is quarantined to a "
           ".corrupt.<hash>.bak sibling first and the damaged indexes are rebuilt with REINDEX — "
           "the same narrow auto-repair the connect-time guard applies. Any other corruption "
           "class is reported and left untouched (fail-closed). Exits 0 when the DB is healthy "
           "or was repaired, non-zero when it is still corrupt."
       )),
]


def _add_home_guard_flags(sub: argparse._SubParsersAction) -> None:
    """``--takeover`` / ``--operator`` (+ ``--keep-home``/``--transfer-home`` on the
    re-homing verbs) on every subcommand the home-session guard polices."""
    for name in kc.HOME_GUARDED_ACTIONS:
        p = sub.choices.get(name)
        if p is None or "foreign_ok" in {a.dest for a in p._actions}:
            continue
        p.add_argument(
            "--takeover", "--foreign-ok", dest="foreign_ok", metavar="REASON",
            help="Act on a card whose home session is another session (or an unhomed card); "
                 "records a takeover event and posts REASON as a comment the home session "
                 "sees. On assign/unblock/promote/triage-resolve it also RE-HOMES the card to "
                 "your session (an OWNERSHIP TRANSFER: children and pings follow; the event "
                 "keeps previous_session + previous_home); reclaim KEEPS the home unless "
                 "--transfer-home. Never on complete, and never for cron/sweep actors. "
                 "Re-home without a status change: hermes kanban edit <id> --session <sid> --takeover R.",
        )
        if name in kc.REHOME_ON_TAKEOVER_ACTIONS:
            home = p.add_mutually_exclusive_group()
            home.add_argument(
                "--keep-home", dest="takeover_home", action="store_const", const="keep", default=None,
                help="With --takeover: act on the card but leave its home session and home "
                     "chat as they are (the default for reclaim).",
            )
            home.add_argument(
                "--transfer-home", dest="takeover_home", action="store_const", const="transfer",
                help="With --takeover: move the card's home to your session and chat -- an "
                     "ownership transfer (the default for assign/unblock/promote/triage-resolve).",
            )
        p.add_argument(
            "--actor", dest="event_actor", metavar="PROFILE",
            help="Automated closer identity (kanban-review-merge-pass, review-card closer, "
                 "land-autopilot) stamped as actor_profile on the events this verb writes, so the "
                 "notify-suppress filter recognises the closer without parsing the summary. Never "
                 "an operator label (default/apollo/aegis/human:*); ignored when a chat session is "
                 "bound (that session is the actor).",
        )
        p.add_argument(
            "--operator", dest="operator", metavar="WHO: WHY",
            help="Operator profiles (apollo/default, aegis) applying a relayed human decision "
                 "to a foreign card; records an operator_override event (status/timing verbs also post "
                 "a FOREIGN CHANGE comment; cite the ruling as 'msg <discord id>').",
        )


def _intermix_optional_positionals(parser: argparse.ArgumentParser) -> None:
    """Let options appear before trailing ``*``/``?`` positionals.

    Stock argparse binds an optional positional (``nargs="*"``/``"?"``) to
    ``[]``/default the moment it meets an option, so
    ``comment <id> --author X "text"`` failed with ``unrecognized arguments:
    text`` once ``text`` became ``nargs="*"`` (#1166). Every leaf parser in
    the kanban tree that owns such a positional is switched to
    ``parse_known_intermixed_args``; parsers with sub-commands are walked,
    not converted (intermixed parsing cannot host subparsers).
    """
    subparser_actions = [
        a for a in parser._actions if isinstance(a, argparse._SubParsersAction)
    ]
    if subparser_actions:
        seen: set[int] = set()
        for action in subparser_actions:
            for child in action.choices.values():
                if id(child) not in seen:
                    seen.add(id(child))
                    _intermix_optional_positionals(child)
        return
    if not any(
        not a.option_strings and a.nargs in ("*", "?") for a in parser._actions
    ):
        return
    base = type(parser)
    if getattr(base, "_kanban_intermixed", False):
        return

    class _Intermixed(base):  # type: ignore[misc, valid-type]
        _kanban_intermixed = True

        def parse_known_args(self, args=None, namespace=None):
            # parse_known_intermixed_args re-enters parse_known_args on
            # py<3.12; the guard makes those inner passes the stock parser.
            if getattr(self, "_kanban_in_intermixed", False):
                return super().parse_known_args(args, namespace)
            self._kanban_in_intermixed = True
            try:
                return self.parse_known_intermixed_args(args, namespace)
            finally:
                self._kanban_in_intermixed = False

    parser.__class__ = _Intermixed


_BOARD_HELP = ("Board slug to operate on. When omitted, a dispatched worker's HERMES_KANBAN_DB "
               "pin names it, or the verb's card id does; otherwise the verb is refused. "
               "There is no current board. Use `hermes kanban boards list` to see all boards.")

# Verbs that take no verb-position ``--board``: ``clone`` is a git operation with no board state,
# ``budget`` owns ``--board`` as a report filter. ``boards …`` accepts it for parity and its
# dispatch ignores it, exactly like the top-level position.
VERB_BOARD_EXCLUDED = frozenset({"clone", "budget", "linear-off", "linear-on"})   # the last two take several boards


def _add_verb_board_flag(sub: argparse._SubParsersAction) -> None:
    """``--board`` after the verb (``create "T" --board X``) on every board-scoped leaf parser.

    It lands in ``verb_board`` (a subparser namespace overwrites the parent's keys, so sharing
    ``board`` would let one position silently win); ``kanban_command`` reconciles the two.
    """
    seen: set[int] = set()

    def walk(action: argparse._SubParsersAction) -> None:
        for name, p in action.choices.items():
            if id(p) in seen or (action is sub and name in VERB_BOARD_EXCLUDED):
                continue
            seen.add(id(p))
            children = [a for a in p._actions if isinstance(a, argparse._SubParsersAction)]
            if children:
                for child in children:
                    walk(child)
            else:
                p.add_argument("--board", dest="verb_board", default=argparse.SUPPRESS,
                               metavar="<slug>", help=_BOARD_HELP)

    walk(sub)


def build_parser(parent_subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    """Attach the ``kanban`` subcommand tree; returns the ``kanban`` parser."""
    kanban_parser = parent_subparsers.add_parser(
        "kanban",
        help="Multi-profile collaboration board (tasks, links, comments)",
        description="Durable SQLite-backed task board shared across Hermes profiles. "
                    "Tasks are claimed atomically, can depend on other tasks, and "
                    "are executed by a named profile in an isolated workspace. "
                    "See https://hermes-agent.nousresearch.com/docs/user-guide/features/kanban.",
    )
    # --board scopes every subcommand to one board's DB; when omitted the
    # DB pin or the verb's card id names it (kanban_board_select.resolve, S7 D2).
    kanban_parser.add_argument("--board", default=None, metavar="<slug>", help=_BOARD_HELP)
    sub = kanban_parser.add_subparsers(dest="kanban_action")
    _add_commands(sub, _SPECS)
    kanban_parser.set_defaults(_kanban_parser=kanban_parser)
    _add_home_guard_flags(sub)
    _add_verb_board_flag(sub)
    _intermix_optional_positionals(kanban_parser)
    _schema_on_usage_error(sub)
    return kanban_parser


def _schema_on_usage_error(sub: argparse._SubParsersAction) -> None:
    """An argparse refusal on a lifecycle verb prints that verb's full schema too (S2, t_cd1bcea4):
    "the following arguments are required: task_id" alone is the one-field-per-refusal shape."""
    from hermes_cli.kanban_verb_input import VERB_SCHEMAS, schema_text

    for name, p in sub.choices.items():
        if name not in VERB_SCHEMAS:
            continue
        base = type(p)

        class _SchemaOnError(base):  # type: ignore[misc, valid-type]
            _verb = name

            def error(self, message):
                # Schema FIRST, the actual refusal LAST: a tool/terminal that tails the
                # output shows the cause, not the example line (2026-10-24: three
                # `--priority p2` refusals read as "the wrapper wants a different shape").
                self.print_usage(sys.stderr)
                self.exit(2, f"{schema_text(self._verb)}\n{self.prog}: error: {message}\n")

        p.__class__ = _SchemaOnError
    _removed_boards_verbs_hint(sub)


# S7 (Q4): verbs deleted with the current-board pointer, and the one line that replaces each.
REMOVED_BOARDS_VERBS = {
    "switch": "boards switch was removed (S7): pass --board <slug> on each verb.",
    "use": "boards use was removed (S7): pass --board <slug> on each verb.",
}


def _removed_boards_verbs_hint(sub: argparse._SubParsersAction) -> None:
    """``boards switch``/``use`` exit 2 with the one line naming what replaced them."""
    boards = sub.choices.get("boards")
    if boards is None:
        return
    base = type(boards)

    class _RemovedVerbHint(base):  # type: ignore[misc, valid-type]
        def _check_value(self, action, value):
            if isinstance(action, argparse._SubParsersAction) and value in REMOVED_BOARDS_VERBS:
                self.exit(2, f"{self.prog}: {REMOVED_BOARDS_VERBS[value]}\n")
            super()._check_value(action, value)

    boards.__class__ = _RemovedVerbHint
