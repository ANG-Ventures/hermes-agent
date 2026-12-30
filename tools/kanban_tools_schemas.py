"""Tool schemas for tools.kanban_tools (model-facing; strings are byte-frozen)."""
from __future__ import annotations

from typing import Any

from hermes_cli import kanban_review_schema as _review_schema
from hermes_cli.kanban_started_by import FLAG_HELP, NOTICE_HELP
from hermes_cli.kanban_workflow import ARCHIVED, DEFAULT_WORKFLOW

KANBAN_LIST_DEFAULT_LIMIT = 50
KANBAN_LIST_MAX_LIMIT = 200

_DESC_TASK_ID_DEFAULT = (
    "Task id. If omitted, defaults to the task the dispatcher spawned "
    "you to work on. That default only exists for a dispatcher-spawned "
    "worker; any other caller has no default and must pass an explicit "
    "task_id (use kanban_list to discover ids)."
)

_DESC_BOARD = (
    "Kanban board slug to target. When omitted: a dispatched worker uses "
    "its own board; a call naming a card id uses that card's board; "
    "kanban_create with parents uses the parent's board. Otherwise the "
    "call is refused: there is no current board, so pass board explicitly."
)


def _prop(type_: str, description: str) -> dict[str, str]:
    return {"type": type_, "description": description}


def _board_schema_prop() -> dict[str, str]:
    """Schema fragment for the optional ``board`` parameter (one place to tweak)."""
    return _prop("string", _DESC_BOARD)


def _schema(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    """Build a tool schema; every kanban tool takes an optional trailing ``board``."""
    return {
        "name": name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": {**properties, "board": _board_schema_prop()},
            "required": required,
        },
    }


KANBAN_SHOW_SCHEMA = _schema(
    "kanban_show",
    (
        "Read a task's full state: body, assignee, parent handoffs, attempts, comments. "
        "It also carries the title and recent events. Use this to (re)orient yourself before "
        "starting work, especially on retries. The response includes a "
        "pre-formatted ``worker_context`` string suitable for inclusion "
        "verbatim in your reasoning. Outside a dispatcher-spawned worker "
        "there is no default task: a bare call returns a pointer to "
        "``kanban_list`` instead of task state."
    ),
    {
        "task_id": _prop("string", _DESC_TASK_ID_DEFAULT),
    },
    [],
)

KANBAN_LIST_SCHEMA = _schema(
    "kanban_list",
    (
        "List Kanban task summaries so an orchestrator can discover work to route. Supports the same core filters as the CLI: assignee, "
        "status, tenant, include_archived, and limit. Returns compact rows "
        "with ids, title, status, assignee, priority, parent/child ids, and "
        "counts. Bounded, with truncation "
        "metadata. Also recomputes ready tasks before listing, matching the "
        "CLI. Orchestrator-only — dispatcher-spawned task workers never see "
        "this tool."
    ),
    {
        "assignee": _prop("string", "Optional assignee/profile filter."),
        "status": {
            "type": "string",
            "enum": [*DEFAULT_WORKFLOW.keys(), ARCHIVED],
            "description": "Optional task status filter.",
        },
        "tenant": _prop("string", "Optional tenant/project namespace filter."),
        "include_archived": {**_prop("boolean", "Include archived tasks."), "default": False},
        "limit": {**_prop("integer", "Optional maximum rows to return."),
                  "default": KANBAN_LIST_DEFAULT_LIMIT, "maximum": KANBAN_LIST_MAX_LIMIT},
    },
    [],
)

KANBAN_COMPLETE_SCHEMA = _schema(
    "kanban_complete",
    (
        "Mark your current task done with a structured handoff for others. Prefer ``summary`` for a "
        "human-readable 1-3 sentence description of what you did; put "
        "machine-readable facts in ``metadata`` (changed_files, "
        "tests_run, decisions, findings, etc). At least one of "
        "``summary`` or ``result`` is required. If you created new "
        "tasks via ``kanban_create`` during this run, list their ids "
        "in ``created_cards`` — the kernel verifies them so phantom "
        "references are caught before they leak into downstream "
        "automation. If you produced deliverable files (charts, PDFs, "
        "spreadsheets, generated images), list their absolute paths "
        "in ``artifacts`` — the gateway notifier will upload them as "
        "native attachments to the human who subscribed to the task, "
        "so the deliverable lands in their chat alongside the summary "
        "instead of being a path they have to fetch by hand."
    ),
    {
        "task_id": _prop("string", _DESC_TASK_ID_DEFAULT),
        "summary": _prop("string", (
                "Human-readable handoff, 1-3 sentences. Appears in "
                "Run History on the dashboard and in downstream "
                "workers' context."
        )),
        "metadata": _prop("object", (
                "Free-form dict of structured facts about this "
                "attempt — {\"changed_files\": [...], \"tests_run\": 12, "
                "\"findings\": [...]}. Surfaced to downstream "
                "workers alongside ``summary``."
        )),
        "result": _prop("string", (
                "Short result log line (legacy field, maps to "
                "task.result). Use ``summary`` instead when "
                "possible; this exists for compatibility with "
                "callers that still set --result on the CLI."
        )),
        "created_cards": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Optional structured manifest of task ids you "
                "created via ``kanban_create`` during this run. "
                "The kernel verifies each id exists and was "
                "created by this worker's profile; any phantom "
                "id blocks the completion with an error listing "
                "what went wrong (auditable in the task's events). "
                "Only list ids you got back from a successful "
                "``kanban_create`` call — do not invent or "
                "remember ids from prose. Omit the field if you "
                "did not create any cards."
            ),
        },
        "artifacts": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Optional list of absolute paths to deliverable "
                "files you produced during this run — generated "
                "charts, PDFs, spreadsheets, images, archives. "
                "Examples: [\"~/q3-revenue.png\", "
                "\"~/report.pdf\"]. The gateway notifier "
                "uploads each path as a native attachment to the "
                "subscribed chat (images embed inline, everything "
                "else uploads as a file) so the deliverable "
                "lands with the completion notification. Skip "
                "intermediate scratch files and references that "
                "are not the deliverable. The path must exist "
                "on disk at completion. Files inside a managed scratch "
                "workspace are copied to durable task attachments before "
                "cleanup; a missing declared scratch artifact keeps the "
                "task in-flight so you can fix the path and retry."
            ),
        },
    },
    [],
)

_WAIT = {"type": "array", "items": {"type": "string"}, "description": "Park conditions: kind:target"}

KANBAN_BLOCK_SCHEMA = _schema(
    "kanban_block",
    (
        "Stop work on this task and route it according to WHY you're stuck. "
        "Set ``kind`` to say which: 'dependency' (waiting on another task — "
        "goes to todo and auto-resumes when that task finishes, no human "
        "needed; refused if no parent task is open), 'deferred' (waiting on "
        "time — set ``until``; parks until then, wakes to ready, pages "
        "nobody), 'needs_input' (you need a human decision/answer), "
        "'capability' (a hard wall: no access, missing credentials, an action "
        "no agent can do), or 'transient' (a flaky failure that may clear). "
        "``reason`` is shown to the human on the board. If a task keeps "
        "getting unblocked and re-blocked for the same reason, it is "
        "auto-escalated to triage. Use for genuine blockers only — don't "
        "block on things you can resolve yourself."
    ),
    {
        "task_id": _prop("string", _DESC_TASK_ID_DEFAULT),
        "reason": _prop("string", (
                "What stopped you, in one or two sentences. kind=needs_input is "
                "refused unless the reason also has a line starting 'Need:' (the "
                "one decision or action), one starting 'Why:' (what it unblocks) "
                "and one starting 'How to reply:' (the exact reply, e.g. A or B). "
                "Every kind except dependency and deferred is refused without a "
                "line saying what ends the wait: 'unblock_when: <kind>:<arg>', "
                "e.g. ruling:<card>-<topic>, pr_merged:<owner>/<repo>#<n>, "
                "card_done:<t_id> or after:+6h."
        )),
        "wait": _WAIT,
        "kind": {
            "type": "string",
            "enum": ["dependency", "deferred", "needs_input", "capability", "transient"],
            "description": (
                "Why you're blocked. 'dependency' waits in todo and "
                "resumes automatically when an incomplete parent finishes; "
                "with no open parent it is refused. 'deferred' waits on "
                "time (requires ``until``). "
                "The others surface to a human. Omit only if none apply."
            ),
        },
        "until": _prop("string", (
            "Wake time for kind='deferred': '+<N>[smhd]' (e.g. '+6h'), "
            "epoch seconds, or ISO-8601."
        )),
    },
    ["reason"],
)

KANBAN_SCHEDULE_SCHEMA = _schema(
    "kanban_schedule",
    (
        "Park your task as 'scheduled' while it waits for a time or external event. This ends the current run. Put the wake "
        "time in ``until`` (or in ``reason`` as ``SCHEDULED_UNTIL=<ISO8601>``): the task is not "
        "dispatched before it and returns to the queue at it. A park with no "
        "wake time is refused unless the task body names an "
        "``unblock_when: event:<name>`` gate."
    ),
    {
        "task_id": _prop("string", _DESC_TASK_ID_DEFAULT),
        "wait": _WAIT,
        "reason": _prop("string", (
            "Reason recorded on the completed run and scheduled event, with "
            "the ``SCHEDULED_UNTIL=<ISO8601>`` wake marker."
        )),
        "until": _prop("string", (
            "Optional ISO8601 wake deadline, e.g. 2026-10-14T09:30:00+03:00; "
            "a stamp without an offset is local time. Beats a marker in ``reason``."
        )),
    },
    [],
)


KANBAN_REQUEST_REVIEW_SCHEMA = _schema(
    "kanban_request_review",
    (
        "Hand a finished, self-verified task to a human or reviewer before it is done. Moves the task to the 'review' "
        "column and notifies the subscriber. Unlike ``kanban_block`` this is "
        "NOT a blocker — it never counts toward unblock-loop detection, so a "
        "task can cycle through review across follow-ups without ever being "
        "falsely escalated to triage. Use this instead of blocking with a "
        "free-form 'review-required:' reason."
    ),
    {
        "task_id": _prop("string", _DESC_TASK_ID_DEFAULT),
        "summary": _prop("string", (
                "What was implemented and how it was verified, in one or "
                "two sentences — shown to the reviewer. Don't paste "
                "the whole diff; the reviewer has the board and the PR."
        )),
        "reviewer": _prop("string", (
                "Reviewer profile to reassign the task to before review "
                "dispatch. Must be a REAL installed profile (the fleet "
                "verifier is 'argus') or the explicit sentinel 'human' / "
                "'human:<name>' for a deliberate human lane. A "
                "placeholder like 'reviewer' is refused — such a card can "
                "never be spawned and would wait forever. Omit to use "
                "config kanban.review_assignee."
        )),
        "metadata": {
            "type": "object",
            "description": (
                "Optional structured handoff facts for the reviewer, such "
                "as changed_files, tests_run, commit, or decisions."
            ),
            "additionalProperties": True,
        },
        "artifacts": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Optional list of absolute paths to deliverable "
                "files this handoff names — generated charts, "
                "PDFs, spreadsheets, images, archives. Examples: "
                "['~/q3-revenue.png', '~/report.pdf']. "
                "A review handoff is the last implementer "
                "transition, so the kernel copies these into the "
                "task's durable attachments before the reviewer's "
                "completion cleans the scratch workspace up, and "
                "the gateway notifier uploads them as native "
                "attachments to the subscribed chat. A missing "
                "declared scratch artifact keeps the task in place "
                "so you can fix the path and retry."
            ),
        },
    },
    ["summary"],
)

KANBAN_REQUEST_CHANGES_SCHEMA = _schema(
    "kanban_request_changes",
    (
        "Reviewer verdict: send the task back to its implementer with required changes. This closes the review "
        "run, reapplies parent dependency gating, and requeues the task without "
        "using block-loop accounting. Only use from a task claimed from the "
        "review column. First post a current-run review_coverage JSON comment "
        f"with lenses ({_review_schema.lens_list_text()}) and "
        f"{_review_schema.coverage_fields_text().split(', ', 1)[1]}. "
        "If a lens cannot run, use kanban_block(kind=capability), not "
        "partial review."
    ),
    {
        "task_id": _prop("string", _DESC_TASK_ID_DEFAULT),
        "reason": _prop("string", (
                "Specific, actionable changes the implementer must make "
                "before requesting another review."
        )),
    },
    ["reason"],
)

KANBAN_HEARTBEAT_SCHEMA = _schema(
    "kanban_heartbeat",
    (
        "Signal you're still alive during a long operation (training, encoding, crawls). Call every few minutes so "
        "humans see liveness separately from PID checks. Pure side "
        "effect — no work changes."
    ),
    {
        "task_id": _prop("string", _DESC_TASK_ID_DEFAULT),
        "note": _prop("string", (
                "Optional short note describing current progress. "
                "Shown in the event log."
        )),
    },
    [],
)

KANBAN_COMMENT_SCHEMA = _schema(
    "kanban_comment",
    (
        "Append a comment to a task's thread. Use for durable notes "
        "that should outlive this run (questions for the next worker, "
        "partial findings, rationale). Ephemeral reasoning doesn't "
        "belong here — use your normal response instead. "
        "A comment states only what the next agent needs; no ACK."
    ),
    {
        "task_id": _prop("string", (
                "Task id. Required (may be your own task or "
                "another's — comment threads are per-task). Outside a "
                "dispatcher-spawned worker there is no default; use "
                "kanban_list to discover ids."
        )),
        "body": _prop("string", "Markdown-supported comment body."),
    },
    ["task_id", "body"],
)

KANBAN_ATTACH_SCHEMA = _schema(
    "kanban_attach",
    (
        "Attach a file to a task, by path (preferred) or inline base64. "
        "Use for genuine file artifacts the next worker or a human should "
        "be able to download — generated reports, images, exports. The "
        "file is stored as a real attachment (not a comment link) under "
        "the task's attachments dir, capped at 25 MB. Prefer "
        "kanban_attach_url when you only have a URL."
    ),
    {
        "task_id": _prop("string", _DESC_TASK_ID_DEFAULT),
        "filename": _prop("string", (
                "File name to store it under (e.g. 'report.pdf'). "
                "Directory components are stripped; only the leaf is kept."
        )),
        "content_base64": {
            "type": "string",
            "description": "The file contents, base64-encoded. Max 25 MB decoded.",
        },
        "content_type": _prop("string", "Optional MIME type (e.g. 'application/pdf')."),
    },
    ["filename", "content_base64"],
)

KANBAN_ATTACH_URL_SCHEMA = _schema(
    "kanban_attach_url",
    (
        "Attach a file to a task by URL (downloaded server-side, max 25 MB). Use when "
        "you have a link rather than the bytes. Only http/https URLs are "
        "accepted."
    ),
    {
        "task_id": _prop("string", _DESC_TASK_ID_DEFAULT),
        "url": _prop("string", "http(s) URL to fetch and store."),
        "filename": _prop("string", (
                "Optional name to store it under. Defaults to the URL "
                "path's leaf component."
        )),
        "content_type": _prop("string", (
                "Optional MIME type override. Defaults to the "
                "Content-Type the server returns."
        )),
    },
    ["url"],
)

KANBAN_ATTACHMENTS_SCHEMA = _schema(
    "kanban_attachments",
    (
        "List a task's attached files, with the absolute on-disk path you can read. "
        "Rows carry id, filename, content_type, size and uploader."
    ),
    {
        "task_id": _prop("string", _DESC_TASK_ID_DEFAULT),
    },
    [],
)

KANBAN_ATTACHMENT_READ_SCHEMA = _schema(
    "kanban_attachment_read",
    (
        "Read one attachment's bytes by id (from kanban_attachments). Works from any "
        "host, including a pool host where the attachment's stored_path does not exist. "
        "Returns filename, size_bytes and sha256 of the whole file, and the content: "
        "`text` when it is UTF-8 and fits the result budget, else `content_base64`. A "
        "worker may read its own card's and its parents' attachments. One read returns at "
        "most 64 KiB; read a larger file in ranges with offset/length until `eof` is true."
    ),
    {
        "attachment_id": _prop("integer", "Attachment id from kanban_attachments (required)."),
        "task_id": _prop("string", _DESC_TASK_ID_DEFAULT),
        "encoding": {"type": "string", "enum": ["auto", "base64"],
                     "description": "auto (default): UTF-8 text when it decodes, else base64. "
                                    "base64: always content_base64."},
        "offset": _prop("integer", "Byte offset to start reading at (default 0)."),
        "length": _prop("integer", "Bytes to read from offset (1..65536, default 65536)."),
    },
    ["attachment_id"],
)

KANBAN_CREATE_SCHEMA = _schema(
    "kanban_create",
    (
        "Create a kanban task, optionally a child of the current one (via ``parents``). Used by "
        "orchestrator workers to fan out — decompose work into child "
        "tasks with specific assignees, link them into a pipeline, "
        "then complete your own task. The dispatcher picks up the new "
        "tasks on its next tick and spawns the assigned profiles. "
        "New cards are portable unless a constraint says otherwise; a "
        "parent link is not a constraint (use workspace_of for that)."
    ),
    {
        "title": _prop("string", "Short task title (required)."),
        "assignee": _prop("string", (
                "Profile name that should execute this task "
                "(e.g. 'researcher-a', 'reviewer', 'writer'). "
                "Required — tasks without an assignee are never "
                "dispatched."
        )),
        "body": _prop("string", (
                "Opening post: full spec, acceptance criteria, "
                "links. The assigned worker reads this as part of "
                "its context."
        )),
        "host": {"type": "string"},
        **{key: {"type": "array", "items": {"type": "string"}}
           for key in ("requires", "reach", "repo", "kind", "scope")},
        "continues": _prop("string", "Transfer an inactive source card's workspace and origin host; source workspace path is cleared."),
        "workspace_of": _prop("string", (
                "Task id whose directory this card works IN: copies its workspace kind and "
                "path, runs on the host it ran on, and keeps its workspace until this card "
                "is done. Refused if that task has no workspace path yet or the workspace "
                "fields conflict.")),
        "parents": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Parent task ids. The new task stays in 'todo' "
                "until every parent reaches 'done'; then it "
                "auto-promotes to 'ready'. Typical fan-in: list "
                "all the researcher task ids when creating a "
                "synthesizer task."
            ),
        },
        "tenant": _prop("string", (
                "Optional namespace for multi-project isolation. "
                "Defaults to the process env's tenant if set."
        )),
        "priority": _prop("integer", (
                "Dispatcher tiebreaker. Higher = picked sooner "
                "when multiple ready tasks share an assignee."
        )),
        "workspace_kind": {
            "type": "string",
            "enum": ["scratch", "dir", "worktree"],
            "description": (
                "Workspace flavor: 'scratch' (fresh tmp dir, "
                "default), 'dir' (shared directory, requires "
                "absolute workspace_path), 'worktree' (git worktree)."
            ),
        },
        "workspace_path": _prop("string", (
                "Absolute path for 'dir' or 'worktree' workspace. "
                "Relative paths are rejected at dispatch."
        )),
        "project": _prop("string", (
                "Optional project id or slug to link the task to. When "
                "set, the task becomes a git worktree under the project's "
                "primary repo with a deterministic branch (project slug + "
                "task id), instead of a random branch."
        )),
        "triage": _prop("boolean", (
                "If true, task lands in 'triage' instead of 'todo' "
                "— a specifier profile is expected to flesh out "
                "the body before work starts."
        )),
        "idempotency_key": _prop("string", (
                "If a non-archived task with this key already "
                "exists, return that task's id instead of creating "
                "a duplicate. Useful for retry-safe automation."
        )),
        "max_runtime_seconds": _prop("integer", (
                "Per-task runtime cap. When exceeded, the "
                "dispatcher SIGTERMs the worker and re-queues the "
                "task with outcome='timed_out'."
        )),
        "initial_status": {
            "type": "string",
            "enum": ["running", "blocked"],
            "description": (
                "Initial card status. Use 'blocked' for tasks that "
                "require immediate human ops (R3 gate) to skip the "
                "brief running-to-blocked transition. 'running' "
                "preserves the usual dispatch path."
            ),
            "default": "running",
        },
        "skills": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Skill names to force-load into the dispatched "
                "worker. The kanban lifecycle is already injected "
                "automatically; use this to pin a task to a specialist "
                "context — e.g. ['translation'] for a translation "
                "task, ['github-code-review'] for a reviewer task. "
                "The names must match skills installed on the "
                "assignee's profile."
            ),
        },
        "goal_mode": {**_prop("boolean", (
                "Run the dispatched worker in a goal loop. When true, "
                "after each turn an auxiliary judge checks the worker's "
                "response against this card's title/body; if the work "
                "isn't done and budget remains, the worker keeps going "
                "in the same session until the judge agrees it's "
                "complete (or the goal-turn budget is exhausted, which "
                "blocks the task for human review). Use this for "
                "open-ended cards where one shot rarely finishes the "
                "work. When false, the worker is a classic single-shot worker."
        )), "default": False},
        "boomerang_wake": _prop("boolean", (
            "Subscription level 'boomerang wake': mechanical wakes on this card "
            "(completed, changes requested, a red own-repo handback, a first crash) are "
            "handled by a background boomerang child instead of a turn in the home "
            "session; the calling chat subscribes as the card's waker. Judgment events and "
            "cards tagged irreversible/spend/outbound always surface. Operator auto-subscriptions "
            "default to kanban.auto_subscribe_boomerang (true); false opts out. Worker creates "
            "do not inherit this default."
        )),
        "started_by": _prop("string", FLAG_HELP),
        "owner_notices": _prop("string", NOTICE_HELP),
        "unhomed": _prop("boolean", (
            "Mint the card with no home session on purpose. Without "
            "it, a create that resolves no home (no session, no homed "
            "parent) is refused."
        )),
        "close_when": _prop("string", "Close on merge, manual, or evidence: <observation>."),
        "completion_contract": {**_prop("string", (
            "Declare at creation: local-only, OWNER/REPO for PR publication, or an exact GitHub PR URL. "
            "PR tasks cannot complete until repository-required exact-head CI passes. On publication pass metadata.published_pr."
        )), "default": "local-only"},
        "goal_max_turns": _prop("integer", (
                "Turn budget for goal_mode workers. Caps how many "
                "continuation turns the worker may take before the task "
                "is blocked for review. Ignored unless goal_mode is "
                "true. Defaults to the goal-engine default (20)."
        )),
        "model": _prop("string", (
                "Pin the dispatched worker to this model instead of "
                "the assignee profile's configured model. Use the "
                "exact model name the target provider expects. Omit "
                "to use the profile default."
        )),
        "provider": _prop("string", (
                "Provider the 'model' belongs to (e.g. 'openrouter' "
                "or 'custom:<name>'). Set this whenever the model "
                "is not from the assignee profile's configured "
                "provider — a model name alone is resolved against "
                "the profile's provider and will fail if it belongs "
                "to a different one. Requires 'model'."
        )),
        "force_model": _prop("string", (
                "Reason to pin a 'model' id the provider's live model list does not "
                "know. Without it an unknown id is refused with the valid list."
        )),
        "allow_flagship": _prop("string", (
                "Reason for a flagship route (a flagship 'model', or an assignee "
                "whose profile default is flagship). Without it such a card is "
                "refused. Recorded as a 'flagship override:' comment. "
                "Operator-only: honoured from an operator label outside a dispatched worker."
        )),
    },
    ["title", "assignee"],
)

KANBAN_UNBLOCK_SCHEMA = _schema(
    "kanban_unblock",
    (
        "Unblock a Kanban task. It moves to ready when all parents are done, "
        "or todo while any parent remains open. Orchestrator-only — only "
        "profiles with the kanban toolset can unblock routed work; "
        "dispatcher-spawned task workers never see this tool."
    ),
    {
        "task_id": _prop("string", "Blocked task id to move to ready or parent-gated todo."),
    },
    ["task_id"],
)

KANBAN_LINK_SCHEMA = _schema(
    "kanban_link",
    (
        "Add a parent→child dependency edge after both tasks already "
        "exist. The child won't promote to 'ready' until all parents "
        "are 'done'. Cycles and self-links are rejected. A running child "
        "is rejected unless the active owning worker is linking its own "
        "card for a dependency handoff."
    ),
    {
        "parent_id": {"type": "string", "description": "Parent task id."},
        "child_id":  {"type": "string", "description": "Child task id."},
    },
    ["parent_id", "child_id"],
)


# ── fork parameters (2026-10-01 parity sync) ───────────────────────────────
# Upstream extracted these schemas from tools/kanban_tools.py; the fork-only
# parameters (premise-satisfied closes, draft override, survivor claims,
# home-session foreign_ok, link kinds, per-card routing, byte-exact attach)
# did not come across, so the model could not send them although the
# handlers accept them (kanban_tools._UNDECLARED_ARGS). Property text is
# fork/main's, verbatim.
_FORK_PROPERTIES: dict[str, dict[str, Any]] = {'KANBAN_LIST_SCHEMA': {'all': {'type': 'boolean',
                                'description': 'Flat view. By default, when this session has a '
                                               'home, only its own cards are returned in full '
                                               "under `tasks` and other sessions' cards are "
                                               'collapsed under `other_sessions`.'}},
 'KANBAN_COMPLETE_SCHEMA': {'superseded_by': {'type': 'string',
                                              'description': 'Evidence pointer for a card whose '
                                                             'premise was ALREADY SATISFIED before '
                                                             'you got to it — the card id, PR url, '
                                                             'or commit sha that did the work '
                                                             '(e.g. "t_0c5ac29a -> #889"). Closes '
                                                             'the task done with outcome '
                                                             '``superseded`` and requires no '
                                                             '``summary``/``result``: the pointer '
                                                             'IS the evidence, and there is no '
                                                             'artifact to hand off. Only use it '
                                                             'after you VERIFIED the premise '
                                                             'against current main — and never '
                                                             'with an empty value, which is '
                                                             'refused. Leave it unset for ordinary '
                                                             'work.'},
                            'draft_ok': {'type': 'string',
                                         'description': 'Only when completion was refused because '
                                                        'the handoff names a DRAFT PR that is '
                                                        'INTENTIONALLY left open, e.g. a CI '
                                                        'vehicle for an upstream PR: the reason. '
                                                        'Recorded as an audited '
                                                        'completion_draft_override event. See '
                                                        'draft_kind for what happens to the PR. '
                                                        'Empty is refused. A merge_hold on a PR '
                                                        'that owes no operator read is refused '
                                                        'unless the reason ends with '
                                                        '`until: <what ends the hold>`.'},
                            'draft_kind': {'type': 'string', 'enum': ['merge_hold', 'keep_draft'],
                                           'description': 'With draft_ok: which override. '
                                                          'merge_hold (default): you want a merge '
                                                          'hold; the kernel sets a ledger hold on '
                                                          'your own draft PR(s), marks them ready so '
                                                          'CI and Prism run, and routes the card to '
                                                          'review (not done). keep_draft: the PR must '
                                                          'stay a draft (stacked or pinned); a '
                                                          "worker's own draft goes to review with "
                                                          'the draft named (only the operator form '
                                                          'closes done).'},
                            'survivor_pr': {'type': ['string', 'array'],
                                            'items': {'type': 'string'},
                                            'description': 'Only when completion already REFUSED '
                                                           'with ``survivor_unavailable``: name '
                                                           'the pull request that holds this '
                                                           "task's implementation, as "
                                                           '``owner/repo#123`` or its github.com '
                                                           'URL. The kernel verifies it against '
                                                           'the remote (it must exist and be OPEN '
                                                           'or MERGED) and records it as the '
                                                           'durable survivor; an unverifiable '
                                                           'claim still refuses. This is the '
                                                           '``--survivor-pr`` escape hatch that '
                                                           'error names. Pass a LIST when more '
                                                           'than one recorded repository vanished, '
                                                           'qualifying every claim as '
                                                           '``<workspace-relative-repo>=owner/repo#123`` '
                                                           '— each vanished repository needs its '
                                                           'own claim, an unqualified one stands '
                                                           'only for a single lost repository, and '
                                                           'a claim naming a repository still on '
                                                           'disk is refused. Never pass it '
                                                           'speculatively — it authorises deleting '
                                                           'a workspace whose work is not pushed.'},
                            'survivor_ref': {'type': ['string', 'array'],
                                             'items': {'type': 'string'},
                                             'description': 'Alternative to ``survivor_pr`` when '
                                                            'the work landed on a branch or tag '
                                                            'rather than a PR: '
                                                            '``<repo-url>#<sha>``. The SHA must be '
                                                            'a current branch/tag tip on that '
                                                            'remote or the completion still '
                                                            'refuses. Use a clean clone URL — a '
                                                            'URL carrying credentials is rejected, '
                                                            'and is redacted before the rejection '
                                                            'is echoed or logged. Repeatable as a '
                                                            'list with the same '
                                                            '``<workspace-relative-repo>=<claim>`` '
                                                            'qualifier as ``survivor_pr``.'},
                            'foreign_ok': {'type': 'string',
                                           'description': "Only when the card's home session is "
                                                          'ANOTHER session and you are not its '
                                                          'assignee: the reason you must act on it '
                                                          'anyway. The action is then allowed and '
                                                          'the reason is posted as a comment the '
                                                          'home session sees. Omit otherwise -- '
                                                          'prefer kanban_comment on foreign '
                                                          'cards.'}},
 'KANBAN_BLOCK_SCHEMA': {'foreign_ok': {'type': 'string',
                                        'description': "Only when the card's home session is "
                                                       'ANOTHER session and you are not its '
                                                       'assignee: the reason you must act on it '
                                                       'anyway. The action is then allowed and the '
                                                       'reason is posted as a comment the home '
                                                       'session sees. Omit otherwise -- prefer '
                                                       'kanban_comment on foreign cards.'}},
 'KANBAN_REQUEST_REVIEW_SCHEMA': {'foreign_ok': {'type': 'string',
                                                 'description': "Only when the card's home session "
                                                                'is ANOTHER session and you are '
                                                                'not its assignee: the reason you '
                                                                'must act on it anyway. The action '
                                                                'is then allowed and the reason is '
                                                                'posted as a comment the home '
                                                                'session sees. Omit otherwise -- '
                                                                'prefer kanban_comment on foreign '
                                                                'cards.'}},
 'KANBAN_REQUEST_CHANGES_SCHEMA': {'coverage': {'type': 'string',
                                                'description': 'Optional review_coverage JSON '
                                                               'object. Recorded on the review run '
                                                               'in the same transaction as the '
                                                               'verdict; required when sending '
                                                               'back a card parked in review with '
                                                               'no active review run.'},
                                   'merge_main': {'type': 'boolean',
                                                  'description': 'The change asked for is a merge of '
                                                                 'main: a handback whose only new '
                                                                 'commit is that merge goes to '
                                                                 'review instead of bouncing as '
                                                                 'merge_only.'},
                                   'answer_ok': {'type': 'boolean',
                                                 'description': 'An answer with no code change is '
                                                                'enough: a handback with no new '
                                                                'commit goes to review when the '
                                                                'worker commented on the card '
                                                                'after this send-back.'},
                                   'foreign_ok': {'type': 'string',
                                                  'description': "Only when the card's home "
                                                                 'session is ANOTHER session and '
                                                                 'you are not its assignee: the '
                                                                 'reason you must act on it '
                                                                 'anyway. The action is then '
                                                                 'allowed and the reason is posted '
                                                                 'as a comment the home session '
                                                                 'sees. Omit otherwise -- prefer '
                                                                 'kanban_comment on foreign '
                                                                 'cards.'}},
 'KANBAN_ATTACH_SCHEMA': {'path': {'type': 'string',
                                   'description': 'Absolute path of the file to attach, as your '
                                                  'terminal sees it (also on a remote ssh/docker '
                                                  'backend). Read byte-exact; no encoding needed. '
                                                  'Over 25 MB is refused and nothing is stored: '
                                                  'compress or split it. Pass this OR '
                                                  'content_base64, not both.'},
                          'expected_sha256': {'type': 'string',
                                              'description': 'SHA-256 hex digest of the original '
                                                             'bytes. Required with content_base64; '
                                                             'optional with path. A mismatch '
                                                             'stores nothing.'}},
 'KANBAN_CREATE_SCHEMA': {'parents_kind': {'type': 'string',
                                           'enum': ['blocks', 'derived-from'],
                                           'description': 'Semantics for every parent edge. '
                                                          "'blocks' (default) = real dependency, "
                                                          "this task waits. 'derived-from' = "
                                                          'provenance only: the parent DISCOVERED '
                                                          'this work (audit/survey/investigation '
                                                          'filing remediation) and the new task is '
                                                          'dispatchable immediately. Use it '
                                                          'whenever you are recording WHERE work '
                                                          'came from rather than what it must wait '
                                                          'for — a DEPLOY must never be gated on a '
                                                          'DISCOVERY.'},
                          'force_reason': {'type': 'string',
                                           'description': 'Near-duplicate override. Creation is '
                                                          'refused when a non-archived card with '
                                                          'the same title (and >=0.8 title+body '
                                                          'similarity) was created in the last '
                                                          '24h; pass why this is not a duplicate '
                                                          'to file anyway (recorded on the card).'},
                          'not_a_duplicate': {'type': 'string',
                                              'description': 'Duplicate-guard override (same as '
                                                             'force_reason). Creation is also '
                                                             'refused when an OPEN card has a '
                                                             '>=0.6 similar title (first 80 '
                                                             'chars) or the same "Momus pass N" + '
                                                             'spec; pass why this is not a '
                                                             'duplicate (recorded on the card).'},
                          'until': {'type': 'string',
                                    'description': 'Mint the card parked until this time '
                                                   '(ISO-8601, epoch seconds or +<N>[smhd]); the '
                                                   'dispatcher wakes it then. Use for a '
                                                   'time-gated card ("after 24 h of shadow"): a '
                                                   'blocks edge alone releases it the instant the '
                                                   'parent closes.'},
                          'i_mean_blocks': {'type': 'boolean',
                                            'description': 'A blocks-edge card whose text reads '
                                                           'time-gated is refused without until. '
                                                           'Pass true when the parent closing '
                                                           'really is the gate (recorded on the '
                                                           'card).'},
                          'wake': {'type': 'boolean',
                                   'description': 'Only with a gateway auto-subscription: also '
                                                  "WAKE this chat's agent (a full turn) on "
                                                  'terminal events, besides the passive '
                                                  'notification line. Default: wake '
                                                  '(kanban.auto_subscribe_wake); pass false for '
                                                  'notify-only. One waker per card; under host '
                                                  'load a wake is sent as a notify.'},
                          'model_override': {'type': 'string',
                                             'description': 'Per-task model override. Pins the '
                                                            'dispatched worker to this model '
                                                            '(the worker is launched with this as '
                                                            'its model) instead '
                                                            "of the assignee profile's default "
                                                            'model. Use this to run one task on a '
                                                            'stronger/cheaper model without '
                                                            'cloning a whole profile. Omit to use '
                                                            'the profile default.'},
                          'reasoning_effort': {'type': 'string',
                                               'enum': ['',
                                                        'none',
                                                        'minimal',
                                                        'low',
                                                        'medium',
                                                        'high',
                                                        'xhigh',
                                                        'max',
                                                        'ultra'],
                                               'description': "Pin the dispatched worker's "
                                                              'reasoning effort for this task. Use '
                                                              "'none' to disable reasoning. Omit "
                                                              'or pass an empty value to inherit '
                                                              'the assignee profile default.'}},
 'KANBAN_UNBLOCK_SCHEMA': {'foreign_ok': {'type': 'string',
                                          'description': "Only when the card's home session is "
                                                         'ANOTHER session and you are not its '
                                                         'assignee: the reason you must act on it '
                                                         'anyway. The action is then allowed and '
                                                         'the reason is posted as a comment the '
                                                         'home session sees. Omit otherwise -- '
                                                         'prefer kanban_comment on foreign '
                                                         'cards.'}},
 'KANBAN_LINK_SCHEMA': {'kind': {'type': 'string',
                                 'enum': ['blocks', 'derived-from', 'after-merge'],
                                 'description': "Edge semantics. 'blocks' (default) = real "
                                                "dependency, the child waits. 'derived-from' = "
                                                'provenance only, the child is independently '
                                                'dispatchable. A DEPLOY must never be gated on a '
                                                'DISCOVERY. \'after-merge\' = the child waits for '
                                                "the parent's PR to MERGE, not for the parent "
                                                'to close; use it when the child is part of the '
                                                "parent's close condition ('blocks' deadlocks). "
                                                'Re-linking an existing pair updates its kind.'},
                        'foreign_ok': {'type': 'string',
                                       'description': "Only when the card's home session is "
                                                      'ANOTHER session and you are not its '
                                                      'assignee: the reason you must act on it '
                                                      'anyway. The action is then allowed and the '
                                                      'reason is posted as a comment the home '
                                                      'session sees. Omit otherwise -- prefer '
                                                      'kanban_comment on foreign cards.'}}}
# fork/main makes kanban_attach take EITHER path OR content_base64+filename.
_FORK_REQUIRED: dict[str, list[str]] = {'KANBAN_ATTACH_SCHEMA': []}


def _apply_fork_properties() -> None:
    for _name, _props in _FORK_PROPERTIES.items():
        _params = globals()[_name]["parameters"]
        for _key, _spec in _props.items():
            _params["properties"].setdefault(_key, _spec)
        if _name in _FORK_REQUIRED:
            _params["required"] = list(_FORK_REQUIRED[_name])


_apply_fork_properties()
