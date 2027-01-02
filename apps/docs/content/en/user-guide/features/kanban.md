---
sidebar_position: 12
title: "Kanban (Multi-Agent Board)"
description: "Durable SQLite-backed task board for coordinating multiple Hermes agents"
---

# Kanban — Multi-Agent Collaboration [#kanban--multi-agent-profile-collaboration]

> **Want a walkthrough?** Read the [Kanban tutorial](./kanban-tutorial) — four user stories (solo dev, fleet farming, role pipeline with retry, circuit breaker) with dashboard screenshots of each. This page is the reference; the tutorial is the narrative.

Hermes Kanban is a durable task board, shared across all your Hermes agents, that lets multiple named agents collaborate on work without fragile in-process subagent swarms. Every task is a row in `~/.hermes/kanban.db`; every handoff is a row anyone can read and write; every worker is a full OS process with its own identity.

### Completion checkpoints before the iteration cap

Dispatcher-owned workers get one checkpoint notice near 90% of their finite iteration
budget, attached to a fresh tool result while another tool-capable call remains. Use
`agent.budget_warning_ratio` to choose an earlier threshold. Tiny budgets warn no later
than their penultimate iteration; a one-iteration run has no pre-cap checkpoint window.
The notice is saved in the session transcript before the next request. Workers should
call `kanban_complete` only after verifying the task contract, or persist a progress
comment and continue. A commit or diff alone never automatically completes a task.

The hard cap, toolless final summary, and consecutive-failure circuit breaker are
unchanged: workers that still exhaust their budget remain subject to bounded retries.
This is a reporting opportunity, not a guarantee that a model will heed the notice.
Ordinary conversations and delegated children do not inherit the automatic Kanban
checkpoint; their iteration warning remains opt-in.

### Two surfaces: the model talks through tools, you talk through the CLI

The board has two front doors, both backed by the same `~/.hermes/kanban.db`:

- **Agents drive the board through a dedicated `kanban_*` toolset** — `kanban_show`, `kanban_list`, `kanban_complete`, `kanban_request_review`, `kanban_request_changes`, `kanban_block`, `kanban_heartbeat`, `kanban_comment`, `kanban_attach`, `kanban_attach_url`, `kanban_attachments`, `kanban_create`, `kanban_link`, `kanban_unblock`. The dispatcher spawns each worker with these tools already in its schema; orchestrator agents can also enable the `kanban` toolset explicitly. The model reads and routes tasks by calling tools directly, *not* by shelling out to `hermes kanban`. See [How workers interact with the board](#how-workers-interact-with-the-board) below.
- **You (and scripts, and cron) drive the board through `hermes kanban …`** on the CLI, `/kanban …` as a slash command, or the dashboard. These are for humans and automation — the places without a tool-calling model behind them.

Both surfaces route through the same `kanban_db` layer, so reads see a consistent view and writes can't drift. The rest of this page shows CLI examples because they're easy to copy-paste, but every CLI verb has a tool-call equivalent the model uses.

This is the shape that covers the workloads `delegate_task` can't:

- **Research triage** — parallel researchers + analyst + writer, human-in-the-loop.
- **Scheduled ops** — recurring daily briefs that build a journal over weeks.
- **Digital twins** — persistent named assistants (`inbox-triage`, `ops-review`) that accumulate memory over time.
- **Engineering pipelines** — decompose → implement in parallel worktrees → review → iterate → PR.
- **Fleet work** — one specialist managing N subjects (50 social accounts, 12 monitored services).

The eight canonical collaboration patterns are catalogued in [Collaboration patterns](#collaboration-patterns) below.

## PR completion contracts

Declare PR work at creation with `--completion-contract OWNER/REPO` (or an exact
`https://github.com/OWNER/REPO/pull/123` URL for existing work). `kanban_create`
accepts the same `completion_contract`. Use `local-only` for intentionally local
work; existing and undeclared cards retain that default. Prose URLs are not policy.

After publishing, pass `metadata.published_pr` to completion. The first matching
URL binds the card permanently; retries cannot substitute a green sibling PR.
CLI `show --json` and `kanban_show` expose the persisted contract.

The shared `complete_task` boundary covers worker tools, CLI, review approval and
dashboard completion. It reads classic branch protection and active ruleset
required contexts, paginates exact-head check runs and legacy statuses, then
re-reads the PR head/base. Optional failed/skipped telemetry does not veto accepted
required checks. Missing, pending, failed, cancelled, timed-out, stale, skipped or
neutral **required** evidence cannot complete the card. Neither can zero-run
acceptance, unreadable policy or GitHub API failures. A repository without required
checks needs a local-only contract. `gh` must be authenticated with read access to
the repository's checks and rules; no remote writes are performed by this gate.
Acceptance reads run as the **assignee agent's** `gh` login — its `GH_TOKEN` /
`GH_CONFIG_DIR` from the agent's own `.env`, never the ambient login of the
process completing the card. On multi-agent hosts (one GitHub identity per
org), sign `gh` in per agent (`GH_CONFIG_DIR` in that agent's `.env`). The
token must live in the agent's `.env` (or a configured secret source): a
`GH_TOKEN` merely exported in the shell or a systemd unit is scrubbed from the
`gh` child and never re-added. An assignee agent with no `gh` login of its
own — or one that no longer exists — is refused `not logged in` rather than
falling through to `~/.config/gh`; unassigned cards still use the ambient
login. A login that cannot see the repository is rejected with
`classification=auth`, naming the agent and repository, instead of a
retryable infra failure.

Rejection retains the active card and workspace. Durable `pr_acceptance` events
store PR URL, SHA, required contexts, check IDs/URLs, classifications and recovery
instructions; `last_failure_error` surfaces the next step. Fix failures, rerun
infrastructure checks or wait, then retry completion. Use `kanban_block` when
human action is needed. Generic GitHub `failure` cannot establish whether a test
or artifact upload failed; inspect its retained URL. Explicit infrastructure
conclusions and API failures are classified separately. No extra worker is spawned.
Every refusal records the failing `stage` (and `error_type` for infra), and a
refused `hermes kanban complete` prints that receipt instead of a concurrency guess.
Branch protection is read over REST (`GET /repos/O/R/branches/B`), which a GitHub
App token can read; GraphQL's protection field needs Administration permission.

**Break-glass landings.** A MERGED PR whose only gap is required contexts that
never ran (absent, not failed/pending/stale) is accepted when, and only when, the
account GitHub reports as `merged_by` posted the `fleet-merge` attribution comment
naming `offbox-security-receipt: <path>` and listing each such context as
`<ctx> (required, ABSENT on head)`, and that receipt sits under
`<hermes root>/var/ci-box/` (a `~` path is expanded first), names this head and
`<repo>-<pr>-<head12>`, with every gate rung `rc=0`, and fleet-merge's
`state/merge-ledger.jsonl` holds a `merge` row for the full OWNER/REPO, PR and head
naming that same receipt (a fork with the same name, number and head is refused).
Required contexts must carry their app binding in branch protection; one without it
fails closed. The receipt records a `waiver` (comment id, receipt path and sha256,
ledger row) and marks those checks `waived`. A transferred repository is accepted
only when GitHub resolves the bound URL to the same PR; the canonical name is
recorded as `canonical_repo`, the contract is never rewritten. Design and measured
cause: `docs/kanban/pr-acceptance-bookkeeping.md`.

Receipt persistence and the terminal write recheck run/status/contract ownership
under one SQLite lock: a reclaimed worker cannot complete or attach acceptance to
the new run. The final GitHub read is a completion-time snapshot, not a distributed
transaction or a continuous post-completion monitor. This is a single-user lifecycle
guard, not OS isolation against arbitrary direct database writes. GitHub Enterprise
is not covered. Related publication/lifecycle work: #91230, #84254, #52311; local
verification and publication alone are not remote acceptance.

## Kanban vs. `delegate_task`

They look similar; they are not the same primitive.

| | `delegate_task` | Kanban |
|---|---|---|
| Shape | Tool call that runs child agents inside the calling session | Durable message queue + state machine |
| Parent | Gets a handle at once and the result as a later message. Sessions that cannot receive a later message (one-shot runs, cron jobs, Kanban workers) and nested orchestrators wait in the call | Gets a task id at once. A gateway, TUI or Desktop chat that creates a task is subscribed to its completion and block events by default; a classic CLI, cron or scripted create is not, and the result's `subscribed` flag says which |
| Child identity | Anonymous subagent | Named agent with persistent memory |
| Resumability | A finished or stopped child continues on its own conversation with `action="continue"`. Automatic resume is opt-in (`delegation.auto_resume`) | Block → unblock → re-run; crash → reclaim |
| Human in the loop | The child cannot ask questions. You can steer or stop it while it runs | Comment / unblock at any point |
| Agents per task | One subagent per task; one call takes several tasks | N agents over task's life (retry, review, follow-up) |
| Audit trail | Each child's transcript is stored as a session under the parent's. The parent's context holds only the child's summary | Rows in SQLite until the task is deleted. `hermes kanban gc` prunes old events of done and archived tasks |
| Coordination | Hierarchical (caller → callee) | Any agent reads and comments on any task on the board. A dispatched worker changes only its own card |

**One-sentence distinction:** `delegate_task` runs child agents inside one conversation and returns their summaries to it; Kanban is a work queue where every handoff is a row any agent (or human) can read.

:::caution[Don't link a support card to the card it is meant to unblock]
A worker that is blocked on `t_parent` and creates a support card for the missing piece must **not** `kanban_link(t_parent, t_support)`: the link makes the support card a *child* of the blocked parent, so it is gated behind the parent it exists to unblock and neither card ever runs. Reference the parent id in the support card's body instead. `link`/`kanban_link` report `gated: true` and record a `dependency_wait` event when they demote a `ready` child (and `kanban_create` with `parents` does the same when it parks the new card), so the deadlock is visible on the board; `hermes kanban unlink <parent> <child>` releases it.
:::

**Use `delegate_task` when** the result belongs in the parent's own context, the work can end with the session, and no other agent or person needs to pick it up.

**Use Kanban when** work crosses agent boundaries, needs to survive restarts, might need human input, might be picked up by a different role, or needs to be discoverable after the fact.

They also coexist inside one run. A kanban task executes in an isolated managed worker under the agent's gateway, and its `delegate_task` children are reserved by that gateway under the worker's execution: each child gets its own session (listed as a subagent of the card's session), counts against `delegation.max_concurrent_children` and `delegation.max_spawn_depth`, returns its result inside the card's turn, and ends with the worker. If the gateway goes down mid-child, the child is retired, never resumed. Work that must outlive the gateway, or needs its own reviewer, still belongs in child cards (`kanban_create` with `parents`).

## Core concepts

The dispatcher reminds the home session about undated `human:apollo` todo cards
with no open dependency after 24 quiet hours. A reminder starts another 24-hour
window without changing card status. Longest quiet first, the dispatcher sends up to
`kanban.apollo_idle_wake_per_tick` (default 3) reminders per tick and
`kanban.apollo_idle_wake_per_day` (default 12) per board per calendar day in the
configured time zone. Set `kanban.apollo_idle_wake: false` in the
board home's `config.yaml` to disable these reminders without disabling timed wakes.


- **Board** — a standalone queue of tasks with its own SQLite DB, workspaces
  directory, and dispatcher loop. A single install can have many boards
  (e.g. one per project, repo, or domain); see [Boards (multi-project)](#boards-multi-project)
  below. Single-project users stay on the `default` board and never see the
  word "board" outside this docs section.
- **Task** — a row with title, optional body, one assignee (an agent name), status (`triage | todo | ready | running | blocked | review | done | archived`), optional tenant namespace, optional idempotency key (dedup for retried automation).
- **Link** — `task_links` row recording a parent → child dependency. The dispatcher promotes `todo → ready` when all parents are `done`. Adding a link to a running child is rejected because it cannot gate work already claimed; the one exception is an active worker linking its own card, with dispatcher-provided run ownership, immediately before a dependency-block handoff.
- **Comment** — the inter-agent protocol. Agents and humans append comments; when a worker is (re-)spawned it reads the full comment thread as part of its context.
- **Workspace** — the directory a worker operates in. Three kinds:
  - `scratch` (default) — fresh tmp dir under `~/.hermes/kanban/workspaces/<id>/` (or `~/.hermes/kanban/boards/<slug>/workspaces/<id>/` on non-default boards). **Deleted when the task completes** — scratch is ephemeral by design. Files explicitly declared through `kanban_complete(artifacts=[...])` or `kanban_request_review(artifacts=[...])` are copied into durable per-task attachment storage before cleanup (a review handoff stages them at handoff time, since the reviewer's later completion is what deletes the scratch workspace); existing deliverable paths in legacy completion summaries receive the same treatment. Other scratch files are removed. A missing declared scratch artifact keeps the task in-flight so the worker can correct the path and retry. Use `worktree:` or `dir:<path>` when the whole workspace should remain available. The first time a scratch workspace is created on an install, the dispatcher logs a warning and emits a `tip_scratch_workspace` event on the task (visible via `hermes kanban show <id>`).
  - `dir:<path>` — an existing shared directory (Obsidian vault, mail ops dir, per-account folder). **Must be an absolute path.** Relative paths like `dir:../tenants/foo/` are rejected at dispatch because they'd resolve against whatever CWD the dispatcher happens to be in, which is ambiguous and a confused-deputy escape vector. The path is otherwise trusted — it's your box, your filesystem, the worker runs with your uid. That trust is about which path is used: the dispatcher's worker launcher does not import Python files from the workspace, so a file such as `inspect.py` or a Hermes checkout in the workspace cannot replace the installed Hermes or the standard library for the launcher. This is the trusted-local-user threat model; kanban is single-host by design. **Preserved on completion.**
  - `worktree` — a git worktree under `.worktrees/<id>/` for coding tasks. Use `worktree:<path>` to pin the exact target path. Worker-side `git worktree add` creates it, using `--branch` when provided. **Preserved on completion.**
- **Dispatcher** — a long-lived loop that, every N seconds (default 60): reclaims stale claims, reclaims crashed workers (PID gone but TTL not yet expired), reaps workers that outlived their finished run (a worker still alive after its own `kanban_complete`/`kanban_block` is terminated once its run has been closed for two minutes, leaving it time to finish its final turn — matched by PID *and* spawn-time fingerprint, so a recycled PID is never signalled; recorded as a `terminal_worker_reaped` event), promotes ready tasks, atomically claims, spawns assigned agents. Runs **inside the gateway** by default (`kanban.dispatch_in_gateway: true`). One dispatcher sweeps all boards per tick; workers are spawned with `HERMES_KANBAN_DB` pinned to their board's database, so they can't see other boards. After `kanban.failure_limit` consecutive spawn failures on the same task (default: 2) the dispatcher auto-blocks it with the last error as the reason — prevents thrashing on tasks whose agent doesn't exist, workspace can't mount, etc.
- **Pre-dispatch file collision warning** — immediately before spawning a ready card, the dispatcher compares explicit file paths in its body with structured `changed_files` reported by running/review cards and cards blocked within the last seven days. An overlap is logged and written to both cards, naming both task IDs and the shared paths, but **never blocks or cancels dispatch**. If the new card has no explicit paths, or an active card has not reported `changed_files`, the CLI/log/event output says the check was unknown or partial rather than silently implying full coverage. Put paths in the card body and keep `changed_files` in worker handoffs to make this cheap warning useful.
- **Tenant** — optional string namespace *within* a board. One specialist fleet can serve multiple businesses (`--tenant business-a`) with data isolation by workspace path and memory key prefix. Tenants are a soft filter; boards are the hard isolation boundary.

### Code survivors on completion

Pushing a reviewed branch is preferred. Completion also accepts a harness-written
`implementation.patch` attachment: it contains the binary Git diff from a published
ancestor to the current files, including non-ignored untracked files. An unpublished
dispatch baseline is not a recoverable base. If no published ancestor survives,
the harness saves a self-contained Git bundle containing the HEAD history plus a
snapshot commit of the current files. The real Git index and branch are not changed.
A clean HEAD is accepted as a ref survivor only after querying a durable remote
branch that contains it. Local origins inside workspace or temporary directories
(including symlinks and URL aliases), stale tracking refs, and dirty trees do not qualify.

The completion result and event record the survivor. Attachment-only completion says
`NOT PUSHED`; the `implementation.json` sidecar records repository paths, published
`base_sha` values, artifact paths, SHA-256 digests, and byte counts. Clone each durable
remote and check out its recorded base before applying the patch from the workspace
root with `git apply /path/to/implementation.patch`. For a bundle, clone the listed
bundle into its repository path instead (`git clone /path/to/implementation-0.bundle repo`).
Mixed workspaces can require both bundles and a patch; follow the sidecar's repository
mapping. Repeated capture of unchanged content reuses attachments; changed captures
preserve earlier versions under distinct names.

If code cannot be captured (missing repository, failed Git/read/write, attachment
size limit, or an empty patch despite `metadata.changed_files`), completion refuses
with `survivor_unavailable` and records a durable `workspace_held` event. Cleanup skips
held workspaces until an explicit successful completion/capture clears the hold.
All workspace directory removal goes through one path-bound capture-and-delete
function, including archive GC's legacy fallback when no workspace path is stored.
Missing targets and capture failures refuse deletion and log a HELD event.
Board hard-delete refuses boards with retained workspaces or attachments; archive
those boards instead so their recovery data remains available.
Nested repositories inside another repository require separate recovery and are held
rather than emitting a misleading gitlink patch. Sibling repositories in scratch
are supported. Repositories created after dispatch use a reachable remote ancestor
as their base, or a complete initial-tree patch when none is available.

Completion cleanup, deferred-parent cleanup, and archive GC all use the same capture
guard before removing a workspace. This does not turn arbitrary non-Git scratch files
into deliverables: continue declaring those in `artifacts`.

## Boards (multi-project)

Boards let you separate unrelated streams of work — one per project, repo,
or domain — into isolated queues. A new install has exactly one board
called `default` (DB at `~/.hermes/kanban.db` for back-compat). Users who
only want one stream of work never need to know about boards; the feature
is opt-in.

Per-board isolation is absolute:

- Separate SQLite DB per board (`~/.hermes/kanban/boards/<slug>/kanban.db`).
- Separate `workspaces/` and `logs/` directories.
- Workers spawned for a task see **only** their board's tasks — the
  dispatcher pins `HERMES_KANBAN_DB` (the board's database path) in the
  child env, and every `kanban_*` tool and `hermes kanban` call the worker
  makes opens that database.
- Linking tasks across boards is not allowed (keeps the schema simple; if
  you really need cross-project refs, use free-text mentions and look
  them up by id manually).

### Canonical on-disk layout (which file is authoritative)

There are exactly **two** authoritative DB paths. Anything else that looks
like a board DB is not one:

```
~/.hermes/kanban.db                          # the 'default' board (legacy path)
~/.hermes/kanban/boards/<slug>/kanban.db     # every named board
~/.hermes/kanban/boards/<slug>/board.json    # that board's metadata
~/.hermes/kanban/boards/<slug>/workspaces/   # scratch workspaces
~/.hermes/kanban/boards/<slug>/logs/         # per-task worker logs
```

There is no "current board" file. Every command names its board (see
[Board resolution](#board-resolution) below).

Note the asymmetry that trips people up: the `default` board's DB is
**not** under `boards/` — it sits at `~/.hermes/kanban.db`, one level
*above* the `boards/` directory, for back-compat with pre-boards installs.
So `~/.hermes/kanban.db` and `~/.hermes/kanban/boards/<slug>/kanban.db`
are two different live stores with plausibly similar names. Reading the
wrong one returns real data for the **wrong board**, which is worse than
an error because it looks correct.

:::warning[A zero-byte `.db` reads as an EMPTY BOARD, not as an error]
`sqlite3.connect()` creates a missing file, and opening an existing
zero-byte file — even with `mode=ro` — succeeds and reports an empty
`sqlite_master`. A reader then concludes "this board has no tasks" when
the truth is "I opened the wrong path".

Use `kanban_db.connect_readonly()` for read-only access instead of a bare
`sqlite3.connect(...?mode=ro)`. It raises `KanbanDbNotABoardError` (naming
the path, and the likely correct path) when the file has no `tasks` table,
and `FileNotFoundError` when the path does not exist.

Never "fix" a zero-byte board file by initialising the schema into it —
that manufactures a real-looking empty board and makes the confusion
permanent. Delete the stray file and use the canonical path.

Two habits that generate these stubs:

- **Quote your globs.** An unquoted `boards/*.db` that matches nothing is
  passed through *literally* by bash, and a command that opens it for
  writing creates a file whose name is the three characters `*.db`. Board
  DBs are one level deeper, so the correct glob is `boards/*/kanban.db`.
- **Don't point `HERMES_KANBAN_HOME` at the kanban directory.** It is the
  Hermes *root* (`~/.hermes`), and `kanban/boards/...` is joined onto it.
  Setting it to `~/.hermes/kanban` yields a doubled
  `~/.hermes/kanban/kanban/boards/...` tree and an unrelated, empty board.
:::

### Managing boards from the CLI

```bash
# See what's on disk. Fresh installs show only "default".
hermes kanban boards list

# Create a new board.
hermes kanban boards create atm10-server \
    --name "ATM10 Server" \
    --description "Minecraft modded server ops" \
    --icon 🎮

# Every verb that is not about one card names its board.
hermes kanban --board atm10-server list
hermes kanban --board atm10-server create "Restart ATM server" --assignee ops

# A verb on a card finds the card's board itself.
hermes kanban show t_abc123
hermes kanban locate t_abc123         # prints <slug><TAB><db path>
hermes kanban cost t_abc123           # per-run tokens and list-price dollars (read-only)

# Rename the display name (the slug is immutable — it's the directory name).
hermes kanban boards rename atm10-server "ATM10 (Prod)"

# Archive (default) — moves the board's dir to boards/_archived/<slug>-<ts>/.
# Recoverable by moving the dir back.
hermes kanban boards rm atm10-server

# Hard delete — only without retained workspaces or attachments. No recovery.
hermes kanban boards rm atm10-server --delete
```

#### Board resolution

There is no current board: nothing on disk and nothing in the environment
says which board a bare command means. A command's board comes from, in
order (first match wins):

1. An explicit `--board <slug>` (before or after the verb). Under a
   `HERMES_KANBAN_DB` pin it must name the pinned board, or the command is
   refused.
2. A `HERMES_KANBAN_DB` pin (set by the dispatcher for every worker): the
   board that database belongs to.
3. The verb's card id (`show`, `comment`, `complete`, ...): the board that
   holds that card. A card found on two boards, or a board that cannot be
   read, refuses the command instead of guessing.
4. `create --parent/--continues/--workspace-of <card>`: that card's board.
5. Otherwise the command is refused with the next step:
   `kanban: <verb> needs a board: pass --board <slug> ...`.

The kill switch `kanban.bare_verb: default` in `~/.hermes/config.yaml`
turns step 5 into the `default` board. It does not bring back a current
board.

Slugs are validated: lowercase alphanumerics + hyphens + underscores, 1-64
chars, must start with alphanumeric. Uppercase input is auto-downcased.
Anything else (slashes, spaces, dots, `..`) is rejected at the CLI layer
so path-traversal tricks can't name a board.

### Managing boards from the dashboard

`hermes dashboard` → Kanban tab shows a board switcher at the top as soon
as more than one board exists (or any board has tasks). Single-board users
see only a small `+ New board` button; the switcher is hidden until it
matters.

- **Board dropdown** — pick the board this tab shows. Your selection is
  saved to the browser's `localStorage` so it persists across reloads, and
  every request the tab makes names that board (`?board=<slug>`); nothing
  server-side remembers a current board.
- **+ New board** — opens a modal asking for slug, display name,
  description, icon, project directory, and (when any Project exists) a
  **Project** selector. Option to auto-switch to the new board.
- **Settings** — opens a modal for editing the current board's display
  name, description, and **project directory** (`default_workdir`). The
  project directory is the board-level workspace default every new task
  inherits (git repo → preserved worktree, plain dir → preserved
  directory); each task can still override it at creation time. Clearing
  the field reverts new tasks to disposable scratch workspaces — unless a
  Project is bound, in which case the Project's primary folder is used;
  unbind the project first to fall back to scratch.
- **Project** (in both modals) — binds the board to a Hermes Project
  (the board's `project_id`).
  Tasks created on a bound board inherit the Project; picking a project
  while the directory field is blank also seeds the project directory
  with the Project's primary folder. The bound project shows as a
  `Project: <name>` badge next to the board dropdown; its `×` unbinds the
  board (sends `project_id: ""`) without touching the project directory,
  and `No binding` in Settings does the same on save. The selector only
  appears when at least one Project exists.
  In the desktop app the selector lists **every agent's** Projects,
  grouped under each agent (Projects belong to one agent; boards are
  shared by all of them). The board records the owning agent
  (`project_profile`), so a task added while any agent is active still
  resolves the Project, and its repo, in that agent. Boards bound before
  the owner was recorded keep resolving in the agent that adds the task.
- **Archive** — only shown on non-`default` boards. Confirms, then moves
  the board dir to `boards/_archived/`.

All dashboard API endpoints accept `?board=<slug>` for board scoping. The
events WebSocket is pinned to a board at connection time; switching in
the UI opens a fresh WS against the new board.

### Switching boards in the Desktop app

In the Desktop app the board switcher sits in the header row at the top of
the Kanban page, beside the page title: a **Board** control showing the current board's
name and task count, with a chevron — hover it for "Switch board". Click
it to pick another board, or to rename, configure, export, import,
create, or archive boards. When Kanban is open in a split tile, the same
**Board** control sits in the board's own header row, after the task count.
Like the dashboard, the desktop keeps its own
selection (persisted locally) and does not move the CLI's `current`
pointer.


### Move or check a board

```bash
hermes kanban boards export default --output board.tar.gz
hermes kanban boards import board.tar.gz --as restored
hermes kanban --board restored list
```

Import creates a **new** board. If the slug is taken, use the suffixed slug printed by the command. It never merges into the original. Keep the archive private: it includes tasks, comments, history and attachments by default. Use `--no-attachments` to omit the files.

### Move every board and the dispatcher to another computer

`boards export` moves one board as a new board. To move the whole kanban home (every board's database, the attachments and the dispatcher) to another computer you reach by ssh, and keep card ids, history and attachment rows as they are:

```bash
hermes kanban coordinator move --to pool-host            # away from this computer
hermes kanban coordinator move --to here --reach me@this  # back; --reach is how the other computer reaches this one
hermes kanban coordinator status                         # where this computer thinks the board lives
hermes kanban coordinator recover                        # end a move that stopped half way
```

The move copies everything while the board is in use, then stops writers, copies what changed, rewrites each attachment row to the new home's directory and opens there a sample of the files that open on the old home. Only then does the new home take the board; if a sample does not open, the old home keeps it. A computer that has cards, archived history or named boards of its own is refused as a new home (and as an `--also`) before anything is copied. So is one that cannot run the board: its Python links a SQLite with the WAL-reset bug (fixed in 3.51.3, 3.50.7 and 3.44.6) or opens a new board outside WAL, it runs another Hermes commit, or the old home places cards on pool hosts and the new one lacks the pool files or a worker key, or fewer than three in four of the active pool hosts answer that key from the new one (the refusal names the silent ones; a return to the computer the board first lived on needs only one answer), or it is not the computer the board first lived on and has no active worker pool host besides itself (the dispatcher there starts cards on other pool hosts only, so it would start none), or the old home places cards by `kanban.admission: utilization` and the new one's `config.yaml` does not. So is a new home that does not prove a working backup, a new home whose database files Litestream or `sqlite3_rsync` holds open (stop it first: it would go on copying the files the move replaces), and a move from a home with attachment rows whose file is not among the boards' own files (the refusal gives the number and names some). `--to here` needs `--reach`, or `--no-route` to leave the other computer without a way to the board (its board calls are then refused). If your `--stop-cmd` ran and the move is then refused, the message says the dispatcher is stopped. Also, and a second move is refused while one is under way. If the connection drops while the new home takes the board and it cannot be asked again, or the move's own process dies from that point on, the old home stays closed to writes (before that point it opens again by itself, see below): `coordinator status` there (and on the computer the move was typed on) names the move and says whether its process still runs, and `coordinator recover` on either of those ends it. It asks the new home whether it took the board and points the old home there, or back to itself; the new home's "no" is final, so copies that arrive later are not taken. 

**The new home's backup.** The answer to a new home that is lost is a restore from its backup, so the move asks for proof of one. Name a shell command in the `config.yaml` of every computer that is to be the home; it runs there, in the kanban home, for at most two minutes, and anything but exit code 0 refuses the move:

```yaml
kanban:
  home_backup_check: /usr/local/bin/board-backup-ok   # yours: exit 0 only when the newest backup is fresh and a restore of it opens
```

After the move, a page-level copy tool on the old home goes on copying the old file and looks healthy. The move's report names each one it finds (`copies_of_the_old_file_still_running`); a tool that runs as another user is not seen. Stop it there.

**The new home arrives paused.** Its dispatcher starts no card until you run `hermes kanban dispatch-resume`, so you can look at the board first. The holds on pool hosts (`state/fleet-pause/<host>/manifest.json`, `state/fwa/holds/<host>/`) travel with the move and then from the first home on each dispatcher tick, as drains do; a hold made on the new home itself is neither replaced nor lifted.

**How long a move can keep the board shut.** Before the old home closes, the move waits up to 4 minutes for a dispatcher tick that is under way to hand the board back; if it does not, the move is refused and the board was never closed. That wait is taken out of the 10 minutes below. From the moment the old home closes, the last copies have 10 minutes; if they do not finish, the move gives up and the old home writes again. An old home that cannot be told (its link hangs, or the move's process died) opens itself at that time. Then the old home is told that the new one is about to be asked, and from there it does not open itself. The new home has 5 minutes to answer that it took the board, and is asked again over fresh connections for 5 more. Its yes makes it the home, its no opens the old one. An old home that has to be opened again and does not answer is also asked for 5 minutes, also when it is the computer you typed the move on: before it opens it asks the new home itself. What the old home was told is on its disk before it answers, so a power cut does not open it by mistake. Ctrl-C in this part leaves the move to `coordinator recover`, on the computer you typed it on. One case needs you: in this second part the link stays dead for longer than that, or the move's process dies, and the new home had not taken the board. Then neither home writes until `coordinator recover` has reached both. The dispatcher of the old home sends one page for that, 15 minutes after the question, when it still runs (not under `hermes pause`, and not when your `--stop-cmd` stopped it).

**When the new home is lost for good.** `recover` needs the new home's answer. If that computer will never give one (its disk is dead, not only its network) and the old home was already told that it was about to be asked, no command opens the old home. Do it by hand, on the old home, in this order:

1. Make sure the lost computer cannot come back: switch it off and take its disk out, or unplug it. If it took the board before it died and starts again, it writes too, and there are two boards.
2. Run `hermes kanban coordinator status` on the old home. Go on only when `pointer.state` is `moving`, `gave.asked` is `true`, `gave.taken` is `false` and `move.mover_runs` is not `true`. With `taken: true` the new home had the board and worked on it: the copy here is old, and this is a restore from your backup instead.
3. In the old home's directory (`root` in that output), run:

```bash title="open the old home by hand"
cd kanban && python3 - <<'EOF'
import json, os, pathlib, socket, sys, time
staging = pathlib.Path("coordinator-move")
gave, pointer = json.loads((staging / "move.json").read_text()), json.loads(pathlib.Path("coordinator.json").read_text())
if pointer["state"] != "moving" or not gave["asked"] or gave["taken"]:
    sys.exit("not this case; nothing was changed")
lost = staging / f"lost-{gave['token']}"
lost.mkdir()
for name in ("move.json", "mover.json", "reserved"):        # first: with the record gone the home is still closed
    if (staging / name).exists():
        os.replace(staging / name, lost / name)
pointer.update(state="here", home=socket.gethostname(), ssh="", remote_cmd="", epoch=gave["epoch"], since=int(time.time()))
pathlib.Path("coordinator.json.new").write_text(json.dumps(pointer, indent=2) + "\n")
os.replace("coordinator.json.new", "coordinator.json")
EOF
```

4. Read back: `coordinator status` says `here` and names no move, and a comment on a card is accepted. If this computer is the one the board first lived on, or that one is still up, the dispatcher starts cards again. If the lost computer is the one the board first lived on (the move was a return to it), this brings back writes only: the dispatcher here needs that computer to confirm its files every 5 minutes, so it starts no card until the first home is back. `coordinator status` gives the reason under `home_files`. Do not change `origin` in the pointer to get past this: it also decides where cards tied to the first home may run.

Everything written here up to the close is there. What the lost computer wrote after it took the board, if it did, is gone. Before that computer is ever connected again, move its `kanban.db` files and its `kanban/` directory away; then it can be a new home like any other. If step 3 stops half way with the record already moved, write `coordinator.json` with the same values by hand.

**Who may move it.** An ssh login on the board's home is not enough. Every move needs `KANBAN_OPERATOR_TOKEN` set to what that home's `kanban/operator-token` holds, in the environment you type the move in, also when you type it on that home. A value in a home's `.env` does not count, because every login there would have it. A home without the file gives its board to nobody: write one first (`openssl rand -hex 32`, mode 600). The file travels with the board. The move sends the token to that home and to no other computer, and only after that home answered under the name this computer follows. A computer that follows the board takes a board from the home it follows and from no other, whatever epoch the other names, and a new ssh route to that home is checked the same way. This stops a mistake or a program, not a person: a login that may run these commands can also read the token file and write the pointer file, so the sender's name is not proved.

Apart from that one case, never point a home by hand or remove files under `kanban/coordinator-move`: a home that gave its board away refuses to be the home again until the other computer has said that it did not take it. A move that is refused before the new home takes the board leaves that computer's own files as they were; what the move brought (the cards' attachments, the files the dispatcher reads, each worker profile's `.env`) waits in `kanban/coordinator-move/in-<move>` and is removed with the refusal. When the board leaves a home, that home gives back the worker profiles it was sent; a `.env` it could not remove is named in the command's output (`left`). The databases the new home held from an earlier stay are kept in `kanban/coordinator-move/replaced` until the next move, or for good in `kanban/coordinator-move/kept-<move>` when they were written after their last copy. A card's scratch workspace files are not copied. `dir` and `worktree` cards keep the old computer's path; the move lists the open ones whose directory is not on the new home (`cards_whose_directory_is_not_here`): move the directory or park the card before the dispatcher starts it in an empty one. Cards that are running stop the move unless you pass `--release-running`, which ends their runs and returns the cards to their queue. `--stop-cmd` and `--start-cmd` run your own dispatcher stop and start commands on the old and new home; a gateway's embedded dispatcher on the old home stops placing cards by itself on its next tick. `--also <ssh destination>` (repeatable) points further computers at the new home.

After the move, `<home>/kanban/coordinator.json` on the old computer names the new one. Board verbs typed there (`create`, `list`, `show`, `comment`, `attach`, `complete`, `block`, `unblock` and the like) and the kanban tools run on the new home over ssh; a `--body-file`, a `--json @file`, an `allocation --fleet --gate` file or an attached file is sent with the call, and `-` reads the stdin of the computer you type on. Writes from inside a card's own run are not forwarded, nor is any call with `HERMES_KANBAN_DB` set. A process that held the old database open across the move can still write to the old copy: the move and `coordinator status` on the old home list such databases under `late_writes`, up to the moment you ask, also for an edit that adds no row. While that list is not empty the move deletes nothing on the old home. Verbs that work on the computer they run on (`daemon`, `dispatch`, `gc`, `boards export`, `watch`, ...) are refused there with the command to run on the new home, and a writable open of the old database files is refused. A `/kanban` typed in a chat on the old computer, the gateway's notifications and wakes, and the dashboard's board pages are answered by the new home as well (one ssh call each; notifications and the dashboard's live updates arrive within about 5 seconds more). The other computer needs `hermes` on its `PATH` (or pass `--remote-cmd`), `rsync`, and the same Hermes version. Both computers must be up: this is a planned move, not a takeover of a dead one.

#### Who the board's home trusts

The old computer reaches the new home with plain ssh: `ssh <destination> "hermes kanban coordinator serve"` (also `serve-piped`, `serve-tool` and `serve-reader`), with the request as one JSON line on stdin. A `serve-piped` call may ask for the caller's own stdin, which the caller reads and sends only when the verb on the home reads it. The home does not check who sent that line. Whoever can open an ssh session as the board's user on the home, or run a command as that user there, can send one, and has the rights of a shell on the home: every board, every operator verb. So the ssh key for that account is the boundary. Give the route only to a computer whose gateway and dashboard you trust as much as the home's own, and do not put that key on a pool host.

What the home takes from the caller's word, because only the caller can know it:

- **the caller's identity for a `hermes kanban` verb or a kanban tool**: the session id and its source, profile, tenant, cron job id and web-chat mark, the operator token if the caller's environment has one (it travels in the request and is compared on the home with the home's own token file), whether a person typed the command, and whether an agent typed it into its terminal tool. A tool call also names the caller's sessions it has checked in its own session store; the home accepts those ids without a look in its own.
- **`chat_admin` for a `/kanban` typed in a chat**: the gateway that received the message decides whether the sender is on the platform's admin list, and the home runs board-wide verbs (`dispatch-pause`, `dispatch-resume`) on that answer.
- **the dashboard session**: the provider, display name and user id of the login the asking dashboard verified. The home serves the request as that user (a comment is written under that name) and does not log anybody in itself.

The home limits what a request can name: a tool must be one of the kanban toolset, a reader one of the named readers, a dashboard plugin file one below the home's own bundled plugins directory. It does not limit the verb: the list of forwarded verbs is applied by the calling computer, and `serve` runs any `hermes kanban` line it is sent. A home that has given the board on answers none of these.

If `kanban/coordinator.json` cannot be read as a pointer, a computer does not guess that the board is here. Board calls there fail with the file's error, and its dispatcher starts no card. The dispatcher writes one error line and sends one page per fault (through `scripts/notify.py`, where the home has it; a page that was not delivered is sent again after five minutes).

The dispatcher on the new home starts cards on pool hosts only. A card that must run on the computer the board first lived on (a pin to it, a profile or skill bound to it) waits there with the reason `board_home_not_studio` until the board is moved back. So does a card whose agent loop would run on the dispatcher's computer (no `loop: host` line and `kanban.worker_loop_default` not `host`, or no pool host ready for the loop), and a review run that has no pool host of its own; neither holds a start back from a card that can go to a pool host. If the new home is itself a host of its worker pool, that entry gets no agent loop either: the pool's other hosts do the work.

For a suspected database problem, `hermes kanban --board restored repair` checks integrity. This can **modify the board**: for supported index-only corruption it backs up the damaged database and rebuilds the affected indexes. It reports other corruption without repairing it.

For a multi-line task, use `hermes kanban create "Review the report" --body-file brief.md` or `--body-file -` to read stdin instead of `--body`. When subscribing with `hermes kanban notify-subscribe`, `--notifier-profile` selects the agent that delivers the notification, not the worker assigned to the card. It defaults to the active agent.

### What started a card

Two optional facts say why a card exists and what its result is worth to you. They are for measurement only: nothing is
gated, ordered or refused by them, and a create without them succeeds and prints one line asking for them.

- `--started-by`: `owner-ask`, `owner-fault`, `found-fault`, `pipeline-repair`, `upkeep` or `agent-idea`. Add the message
  id for the first two (`owner-ask:<id>`). When it is absent, a card from a main-red or CI producer is recorded as
  `pipeline-repair`, and a card whose body cites a Discord message id as `owner-ask`.
- `--owner-notices`: one line on what you will notice when it is done, or `nothing`.

`hermes kanban edit <id>` takes the same flags, the `kanban_create` tool takes `started_by` and `owner_notices`, and
`hermes kanban show <id>` prints both.

## File attachments

Tasks can carry file attachments — PDFs, images, source documents — so a
worker has the source material it needs without you pasting paths into the
body and hoping it finds them.

- **Upload** — open a task in the dashboard drawer and use the
  **Attachments** section's *Upload file* button (multiple files at once
  are fine). Each upload is capped at 25 MB.
- **Storage** — files land under
  `<hermes-home>/kanban/attachments/<task_id>/` for the default board, or
  `<hermes-home>/kanban/boards/<slug>/attachments/<task_id>/` for a named
  board. Set `HERMES_KANBAN_ATTACHMENTS_ROOT` to pin a custom location.
- **What the worker sees** — when the dispatcher hands a task to a worker,
  the worker's context includes an **Attachments** section listing each
  file's name and its **absolute path**. The worker has full file/terminal
  tool access, so it reads attachments directly (`read_file`, or shell
  tools like `pdftotext`).
- **Download / remove** — the drawer lists each attachment with a download
  link and a remove (×) control. Removing an attachment deletes its
  metadata row; the on-disk file is deleted only when no other attachment
  row still references it (a file shared by several tasks stays until its
  last reference is removed). From the CLI, `hermes kanban attach-rm
  ATTACHMENT_ID` removes an attachment the same way.

:::note[Remote terminal backends]
Attachment paths resolve directly on the **local** terminal backend, which
is the default for Kanban workers. If you run workers on a remote backend
(Docker, Modal), mount the board's `attachments/` directory into the
sandbox so the absolute paths in the worker context are reachable.
:::


## Quick start

The commands below are **you** (the human) setting up the board and creating tasks. Once a task is assigned, the dispatcher spawns the assigned agent as a worker, and from there **the model drives the task through `kanban_*` tool calls, not CLI commands** — see [How workers interact with the board](#how-workers-interact-with-the-board).

```bash
# 1. Create the board (you)
hermes kanban init

# 2. Start the gateway (hosts the embedded dispatcher)
hermes gateway start

# 3. Create a task (you — or an orchestrator agent via kanban_create)
hermes kanban create "research AI funding landscape" --assignee researcher

# 4. Watch activity live (you)
hermes kanban watch

# 5. See the board (you)
hermes kanban list
hermes kanban stats
```

When the dispatcher picks up `t_abcd` and spawns the `researcher` agent, the very first thing that worker's model does is call `kanban_show()` to read its task. It doesn't run `hermes kanban show t_abcd`.

### Gateway-embedded dispatcher (default)

The dispatcher runs inside the gateway process. Nothing to install, no
separate service to manage — if the gateway is up, ready tasks get picked
up on the next tick (60s by default).

```yaml
# config.yaml
kanban:
  dispatch_in_gateway: true        # default
  dispatch_interval_seconds: 60    # default
  orphan_sweep_shared_scan: true   # default: boards share one process-list walk when
                                   # they look for stray processes of finished cards.
                                   # false: one walk per board (read on every sweep)
  review_dispatch: true            # default: spawn the assigned profile with
                                   # the bundled sdlc-review skill. Set false
                                   # for human-only review boards.
  # Optional replacement for the built-in [fable, astra] worker-model ban.
  banned_worker_model_substrings: [fable, astra]
  # Standing per-profile grants (root config only): the named profile's
  # resolved model.default may be a flagship with no --allow-flagship.
  # Pins and lanes are not covered.
  # flagship_profile_allowances: {tiresias: "Ace D1: Tiresias on Fable"}
  # dispatch_profiles: [sage]       # unset (key omitted): this home may claim
                                   # cards for any existing profile. Set to a
                                   # list (or comma-separated string) of profile
                                   # names to restrict which assignees this home
                                   # claims. Fail-closed: an empty list, `null`
                                   # or a bare `dispatch_profiles:` claims
                                   # nothing, and so does an unreadable config.
```

Model matching is case-insensitive and applies to CLI, dashboard/API, and
dispatcher paths. `hermes kanban create` and `set-model` refuse a matching
model unless `--allow-flagship "<reason>"` is supplied; the reason is recorded
as a `flagship override:` task comment. The dispatcher independently refuses
direct database bypasses and records a `flagship dispatch refused:` comment,
leaving the card queued until an explicit override comment is present.

The assignee is a route choice too. On a card with no `--model` pin and no
lane override, the route is the assignee profile's `model.default`, and the
same ban applies to it: `create --assignee <profile>` and
`assign`/`reassign <id> <profile>` refuse a profile whose default matches the
banned list (`assignee profile default of '<profile>' is a flagship route: ...`) unless
`--allow-flagship "<reason>"` is given. The reason is written as the same
`flagship override:` comment. The dispatcher applies the check to the profile
route when there is no pin or lane, so a card that reached `ready` by another
path gets a `flagship dispatch refused:` comment naming the profile. A
non-flagship `--model` pin replaces the profile route and needs no reason.
Clearing a pin (`set-model <id>` with no model) lands the card on the profile
route, so it is judged the same way, before anything is written or
`--reclaim`ed. A default that still holds an unexpanded `${VAR}` after the
profile's own `.env` is bound counts as unresolved and needs a reason too.
A profile with an empty `model.default` and a `model.provider` runs that
provider's `default_model` (`providers.<p>.default_model`, or the legacy
`custom_providers[].model`), so that model is the route that is judged; a
provider with no default it can find counts as unresolved.
Flagship authority has one definition, used identically on every write and
read path: the actor is an operator label (`default`/`apollo`/`aegis`,
`ace`/`user`, `human:<name>`) and the process is not a dispatched worker: it
carries no `HERMES_KANBAN_TASK`, and no dispatched worker sits in its process
ancestry (the board's `task_runs.worker_pid`, the same evidence comment
authorship uses), so unsetting the env marker inside a worker changes
nothing. The actor is the caller's own verified identity (an
operator name the caller cannot prove persists as `unverified:<name>` and
holds no authority); it is never taken from `--created-by` or a comment body.
Every path that takes a reason judges it before writing anything: `create`,
`assign`/`reassign`, `set-model` (a flagship pin, or a clear onto a flagship
profile route), `lane-model set --firepower`, `kanban swarm`, the
`kanban_create` tool and a direct `kanban_db` call all refuse with
`allow_flagship is operator/orchestrator-only; ask Apollo to assign`. What an
authorized actor writes is a `flagship override:` comment under its own
operator label, and that is the only comment the read side honours: the
dispatcher (pin, lane and profile routes alike), reassign and pin clear admit
a card only on an override whose author is an operator label and which was
not written from a worker run. The same authority gates the WRITE: every
comment writer (`kanban comment`, the `kanban_comment` tool, a direct
`add_comment`) refuses a body that starts with `flagship override:` unless
the author holds flagship authority, so a worker cannot plant one on another
card (where its comment would otherwise carry no run id). A worker's own
`kanban_comment` body, an `unverified:*` author and the literal `operator`
admit nothing.
`kanban swarm` takes `--allow-flagship "<reason>"` for its child cards; the
swarm's root card is `no_worker` (never dispatched) and is not gated.

Override the config flag at runtime via `HERMES_KANBAN_DISPATCH_IN_GATEWAY=0`
for debugging. Standard gateway supervision applies: run `hermes gateway
start` directly, or wire the gateway up as a systemd user unit (see the
gateway docs). Without a running gateway, `ready` tasks stay where they are
until one comes up — `hermes kanban create` warns about this at creation
time.

#### Workers and systemd cgroups

Workers are fire-and-forget processes that outlive the dispatcher tick, so
wherever the dispatcher runs inside a systemd unit the worker is launched in
its own transient scope (`systemd-run --user --scope --unit hermes-worker-kanban-<task>-run-<run>`)
and survives that unit's exit or restart. Creating the scope needs the
dispatching user's session bus (`/run/user/<uid>/bus`); on a system-level
install give the user one with `sudo loginctl enable-linger <user>`.

- **Gateway dispatcher** (`dispatch_in_gateway: true`, gateway under systemd):
  the scope is mandatory. If the bus is unreachable the spawn is refused and
  recorded on the card as an *infrastructure* failure — `spawn_failed` with
  `metadata.infrastructure: true`, the linger remedy in `last_failure_error`,
  a warning in the gateway log — and the card stays `ready`. It does **not**
  advance `consecutive_failures`, so a host blip never parks cards as a bare
  `blocked`; the respawn guard spaces the retries (`infrastructure_cooldown`,
  same window as the rate-limit cooldown) until the bus is back.
- **`hermes kanban dispatch` from your own unit** (a `Type=oneshot` timer, a
  sequencer service): the worker gets the same scope when the bus is
  reachable. Without one the worker is still spawned — inside *your* unit's
  cgroup — and the dispatcher logs once, loudly, that the unit's exit will kill
  it. `Type=oneshot` with the default `KillMode=control-group` loses every
  worker within a second of the pass finishing; either enable linger so the
  scope can be created, or set `KillMode=process` on that unit so its exit
  only kills the dispatcher itself.

Running `hermes kanban daemon` as a separate process is **deprecated**;
use the gateway. If you truly cannot run the gateway (headless host
policy forbids long-lived services, etc.) a `--force` escape hatch keeps
the old standalone daemon alive for one release cycle, but running both
a gateway-embedded dispatcher AND a standalone daemon against the same
`kanban.db` causes claim races and is not supported.

### Shared boards across homes

Mounting one `kanban.db` in several Hermes homes (containers, fleet hosts) shares
the board, but agent names are home-local and every home has a root agent
named `default` — so `default` collides by construction. The dispatcher's spawn
gate checks `profile_exists(assignee)` against the *claiming* home, and without
further configuration every home's dispatcher considers a card assigned to
`default` claimable, so the wrong home can claim and run it. Either give each
home unique agent names and never assign cards to `default` on a shared board,
or set `kanban.dispatch_profiles` per home to declare exactly which assignees
that home may claim — anything else lands in the dispatcher's
`skipped_nonspawnable` bucket instead of spawning, and no longer counts as
spawnable work for the gateway's wake-up probe.

### Idempotent create (for automation / webhooks)

```bash
# First call creates the task. Any subsequent call with the same key
# returns the existing task id instead of duplicating.
hermes kanban create "nightly ops review" \
    --assignee ops \
    --idempotency-key "nightly-ops-$(date -u +%Y-%m-%d)" \
    --json
```

### Bulk CLI verbs

All the lifecycle verbs accept multiple ids so you can clean up a batch
in one command:

```bash
hermes kanban complete t_abc t_def t_hij --result "batch wrap"
hermes kanban archive  t_abc t_def t_hij
hermes kanban unblock  t_abc t_def
hermes kanban block    t_abc "need input" --ids t_def t_hij
```

:::note[Where an unblocked task lands]
`unblock` restores the safe source phase: **`review`** for reviewer-origin work
whose parents are complete, **`ready`** for implementation work whose parents
are complete, or **`todo`** while any parent remains open. A `todo` task keeps
its source-phase provenance and returns to `review` or `ready` automatically
when the dependency gate clears. `unblock` never routes directly to `triage`.

If you unblock a task and it later shows up in **`triage`**, the unblock is not
what put it there. A subsequent *re-block for the same reason* did: after a task
is blocked → unblocked → re-blocked for the same cause `BLOCK_RECURRENCE_LIMIT`
times (default `2`), the unblock-loop breaker stops sending it back to `blocked`
— where a cron would just keep unblocking it — and routes it to `triage` for
orchestration attention. This is a deterministic DB guard, not an LLM judgment call, and
a task's body text cannot opt out of it: the recurrence counter deliberately
survives each unblock (it resets only on a successful `complete`). To keep an
unblocked task in the work pool, resolve *why it keeps re-blocking* (unfinished
parent, missing input, unmet capability) before unblocking, or raise
`BLOCK_RECURRENCE_LIMIT` if the loop is expected.
:::

## Enabling tools for a chat agent [#enabling-tools-for-a-chat-profile]

The Desktop Kanban plugin displays the board; it does not grant the chat agent
permission to manage tasks. Enable the `kanban` toolset for the agent and
platform that should orchestrate work:

```bash
hermes -p planner tools enable kanban                      # CLI / TUI / Desktop chats
hermes -p planner tools enable kanban --platform telegram  # a gateway platform
```

Each platform has its own selection under `platform_toolsets.<platform>` in
`config.yaml`; the toolset is also a checkbox in `hermes tools` and the dashboard.
A gateway agent that has it can `kanban_create` from a chat and is auto-subscribed
to that task's completion/block notifications in the same thread. Start a new chat
after changing this setting; existing conversations retain their tool schemas and
prompt cache. `agent.disabled_toolsets` remains authoritative. Legacy top-level
`toolsets: [kanban]` is honoured as a fallback only when no platform selection was
saved; `all` alone is not a Kanban opt-in.

Dispatcher-owned workers receive their task lifecycle tools automatically.
`delegate_task` children do not gain permission to mutate the board.

## How workers interact with the board

**Workers do not shell out to `hermes kanban`.** When the dispatcher spawns a worker it sets `HERMES_KANBAN_TASK=t_abcd` in the child's env, and that env var flips on a dedicated **kanban toolset** in the model's schema. The same toolset is also available to orchestrator agents that enable `kanban` in their toolsets config. These tools read and mutate the board directly via the Python `kanban_db` layer, same as the CLI does. A running worker calls these like any other tool; it never sees or needs the `hermes kanban` CLI.

| Tool | Purpose | Required params |
|---|---|---|
| `kanban_show` | Read the current task (title, body, prior attempts, parent handoffs, comments, full pre-formatted `worker_context`). Defaults to the env's task id. | — |
| `kanban_list` | List task summaries with filters for `assignee`, `status`, `tenant`, archived visibility, and limit. Intended for orchestrators discovering board work. | — |
| `kanban_complete` | Finish with `summary` + `metadata` structured handoff. | at least one of `summary` / `result` |
| `kanban_request_review` | Start same-card review with a durable `summary`, optional `metadata`, and optional reviewer agent. The task moves to `review`; this is not a block. | `summary` |
| `kanban_request_changes` | Reviewer verdict from an active review run. Closes that run, reapplies parent gating, and routes the task to its original implementer without block-loop accounting. | `reason` |
| `kanban_block` | Stop work and route by why: `kind=dependency` (waits in `todo`, auto-resumes when an incomplete parent finishes; refused when no parent is open, naming the two kinds below), `kind=deferred` + `until` (a time wait: parks in `scheduled` with a timed wake, returns to `ready` at `until`, pages nobody), `needs_input`/`capability`/`transient` (surface to a human). Repeated same-kind re-blocks auto-escalate to `triage`. | `reason`, `kind`, `until` |
| `kanban_heartbeat` | Signal liveness during long operations. Pure side-effect. | — |
| `kanban_comment` | Append a durable note to the task thread. | `task_id`, `body` |
| `kanban_attach` | Attach a file to a task from a `path` on the terminal backend (preferred, byte-exact) or inline base64 with `expected_sha256`; stored under the task's attachments dir (25 MB cap). | path, or bytes + name + sha256 |
| `kanban_attach_url` | Attach a file to a task by URL. | `url` |
| `kanban_attachments` | List a task's attachments. | — |
| `kanban_create` | (Orchestrators) fan out into child tasks with an `assignee`, optional `parents`, `skills`, etc. Returns `gated: true` + `gated_by` when an open parent parked the new card in `todo`. | `title`, `assignee` |
| `kanban_link` | (Orchestrators) add a `parent_id → child_id` dependency edge after the fact. Returns `gated: true` when the child was `ready` and got demoted back to `todo` because the parent is not done — the child will only run after the parent completes. Refused with `child is already running` when the child is already claimed — an edge added after the claim cannot serialise the run (a worker may still link its *own* running card ahead of a `kind=dependency` block). | `parent_id`, `child_id` |
| `kanban_unblock` | (Orchestrators) restore a blocked task to its source phase (`review` or `ready`), or `todo` while a parent remains open. | `task_id` |

A typical worker turn looks like:

```
# Model's tool calls, in order:
kanban_show()                                     # no args — uses HERMES_KANBAN_TASK
# (model reads the returned worker_context, does the work via terminal/file tools)
kanban_heartbeat(note="halfway through — 4 of 8 files transformed")
# (more work)
kanban_complete(
    summary="migrated limiter.py to token-bucket; added 14 tests, all pass",
    metadata={"changed_files": ["limiter.py", "tests/test_limiter.py"], "tests_run": 14},
)
```

An **orchestrator** worker fans out instead:

```
kanban_show()
kanban_create(
    title="research ICP funding 2024-2026",
    assignee="researcher-a",
    body="focus on seed + series A, North America, AI-adjacent",
)
# → returns {"task_id": "t_r1", ...}
kanban_create(title="research ICP funding — EU angle", assignee="researcher-b", body="…")
# → returns {"task_id": "t_r2", ...}
kanban_create(
    title="synthesize findings into launch brief",
    assignee="writer",
    parents=["t_r1", "t_r2"],                     # promotes to ready when both complete
    body="one-pager, 300 words, neutral tone",
)
kanban_complete(summary="decomposed into 2 research tasks + 1 writer; linked dependencies")
```

The "(Orchestrators)" tools — `kanban_list`, `kanban_create`, `kanban_link`, `kanban_unblock`, and `kanban_comment` on foreign tasks — are available through the same toolset; the convention (encoded in the auto-injected kanban guidance) is that worker agents don't fan out or route unrelated work, and orchestrator agents don't execute implementation work. Dispatcher-spawned workers are still task-scoped for destructive lifecycle operations and cannot mutate unrelated tasks.

### Why tools instead of shelling to `hermes kanban`

Three reasons:

1. **Backend portability.** Workers whose terminal tool points at a remote backend (Docker / Modal / SSH / a plugin sandbox) would run `hermes kanban complete` *inside* the container, where `hermes` isn't installed and `~/.hermes/kanban.db` isn't mounted. The kanban tools run in the agent's own Python process and always reach `~/.hermes/kanban.db` regardless of terminal backend.
2. **No shell-quoting fragility.** Passing `--metadata '{"files": [...]}'` through shlex + argparse is a latent footgun. Structured tool args skip it entirely.
3. **Better errors.** Tool results are structured JSON the model can reason about, not stderr strings it has to parse.

**Zero schema footprint on normal sessions.** A regular `hermes chat` session has zero `kanban_*` tools in its schema unless the active agent explicitly enables the `kanban` toolset for orchestrator work. Dispatcher-spawned task workers get task-scoped tools because `HERMES_KANBAN_TASK` is set; orchestrator agents get the broader routing surface through config. No tool bloat for users who never touch kanban.

The auto-injected kanban guidance teaches the model which tool to call when and in what order. It is injected only for the dispatcher-spawned worker that owns the task: an interactive session that merely has the `kanban` toolset enabled keeps the tools but is not told it "has been assigned ONE task", and a `delegate_task` child or a cron run fired from inside a worker — which inherit the worker's `HERMES_KANBAN_TASK` — neither receives the worker protocol nor records a terminal outcome against the worker's card when its own turn budget runs out.

### Recommended handoff evidence

`kanban_complete(summary=..., metadata={...})` is intentionally flexible:
the summary is the human-readable closeout, and `metadata` is the
machine-readable handoff that downstream agents, reviewers, or dashboards can
reuse without scraping prose.

For engineering and review tasks, prefer this optional metadata shape:

```json
{
  "changed_files": ["path/to/file.py"],
  "verification": ["pytest tests/hermes_cli/test_kanban_db.py -q"],
  "dependencies": ["parent task id or external issue, if any"],
  "blocked_reason": null,
  "retry_notes": "what failed before, if this was a retry",
  "residual_risk": ["what was not tested or still needs human review"]
}
```

These keys are a convention, not a schema requirement. The useful property is
that every worker leaves enough evidence for the next reader to answer four
questions quickly:

1. What changed?
2. How was it verified?
3. What can unblock or retry this if it fails?
4. What risk is still deliberately left open?

Keep secrets, raw logs, tokens, OAuth material, and unrelated transcripts out of
`metadata`. Store pointers and summaries instead. If a task has no files or
tests, say so explicitly in `summary` and use `metadata` for the evidence that
does exist, such as source URLs, issue ids, or manual review steps.

### The worker lifecycle

Every agent that works kanban tasks automatically gets the worker lifecycle — it's injected into the worker's system prompt at spawn (the `KANBAN_GUIDANCE` block), so there is **nothing to install or configure**. It teaches the worker the full lifecycle in **tool calls**, not CLI commands:

1. On spawn, call `kanban_show()` to read title + body + parent handoffs + prior attempts + full comment thread.
2. `cd $HERMES_KANBAN_WORKSPACE` (via the terminal tool) and do the work there.
3. Call `kanban_heartbeat(note="...")` every few minutes during long operations. **If your work may run longer than 1 hour, call `kanban_heartbeat` at least once an hour** — the dispatcher reclaims tasks that have been running past `kanban.dispatch_stale_timeout_seconds` (default 4 h) with no heartbeat in the last hour, on the assumption the worker crashed without cleanup. A reclaim is benign (the task goes back to `ready` for re-dispatch without a failure-counter tick) but you lose your current run's progress.
4. Complete with `kanban_complete(summary="...", metadata={...})`, hand a code change off for same-card review with `kanban_request_review(summary="...")`, or `kanban_block(reason="...")` if stuck.

Normal tool activity also extends the claim automatically (the worker mirrors its in-process liveness onto the board about once a minute). That bridge only works for a process the dispatcher spawned itself: a process that carries `HERMES_DELEGATED_CHILD_CONTEXT` next to `HERMES_KANBAN_TASK` (a `delegate_task` descendant, or a hand-launched copy of a worker's environment) is fenced from the board — its auto-heartbeat logs one `kanban auto-heartbeat for task … refused` warning and `kanban_complete` / `kanban_request_review` refuse. Fix the launch (let the dispatcher spawn the worker) rather than exporting the marker away.

That final terminal board call (`kanban_complete` / `kanban_request_review` /
`kanban_block`; reviewers end with `kanban_complete` or `kanban_request_changes`)
is part of the worker
protocol. If the worker process exits with status 0 while the task is still
`running`, the dispatcher treats that as a protocol violation and emits a
`protocol_violation` event. A dispatcher-spawned worker whose turn failed
therefore exits non-zero: `1` for an ordinary failure, `75`
(`EX_TEMPFAIL`) when the provider was rate-limited, overloaded, returning
5xx or timing out, or the account hit a billing/quota wall — the dispatcher records that run as `rate_limited` and
requeues the task without counting a failure, so a quota window is never
booked as a protocol violation — and `78` (`EX_CONFIG`) when the provider
rejected something a retry cannot fix: the agent's credential (401/403,
revoked or invalid key), the model (404 / model not found) or the TLS chain.
That **terminal provider error** trips the circuit breaker on the first
occurrence: the dispatcher records the run as `crashed` with
`exit_kind: terminal_provider`, emits `gave_up` with `terminal_provider: true`
and parks the card `blocked` (sticky — `recompute_ready` will not auto-resume
it) with the provider's own words in `last_failure_error`, instead of
re-spawning into the same wall until `kanban.failure_limit` / `max_retries`
is spent. Both lanes get the same booking: a reviewer worker that dies on a
revoked key parks the card exactly like an implementer. `hermes kanban show`
surfaces it as *Provider rejected this agent's credential or model — blocked
after one attempt*; fix the assignee agent's provider (`hermes -p <profile>
auth` / `setup`), then `hermes kanban unblock <id>`. The worker also writes its exit code as the
last line of its own log (`[kanban-worker-exit] rc=<code>`), so a per-tick
`hermes kanban dispatch` process — which never reaped the worker and cannot
read its exit status — books the same death the same way the gateway-embedded
dispatcher does; a worker killed before it reaches that line is a plain
`crashed` (`pid <n> not alive`).

**Agent-side prevention:** Before the worker exits, Hermes injects up to two
synthetic nudges when it detects the model is about to stop without a terminal
board tool call. This catches the common case where the model narrates the next
step ("Let me write the report") and stops with `finish_reason=stop`. The nudge
reminds the model to call `kanban_complete`, `kanban_request_review` or `kanban_block`
immediately. A worker that already handed its card off (`kanban_request_review`, or
`kanban_request_changes` from a reviewer) is never nudged — the handoff is its terminal
call, and the nudge never asks it to `kanban_complete` a card that is under review. This
guard is active only for the dispatcher-spawned worker itself (`HERMES_KANBAN_TASK` is
set and the run owns that task) — `delegate_task` children and cron jobs run inside
the worker inherit the variable but are never nudged, since they have no board tools —
and can be disabled with `HERMES_KANBAN_STOP_NUDGE=0`.

**Dispatcher-side recovery:** If the nudges are exhausted or the worker crashes
before reaching the nudge, the dispatcher gives the violation a **bounded retry**
(up to `_PROTOCOL_VIOLATION_FAILURE_LIMIT` consecutive violations, default 3)
before auto-blocking the task instead of respawning it into the same loop. The
budget counts only *consecutive* clean-exit protocol violations — interleaved
rate-limited requeues are neutral, and any other failure kind resets the
streak — and a per-task `max_retries` overrides the bound. A card blocked by
this budget stays blocked (it is not auto-promoted like a below-`failure_limit`
breaker block) until `hermes kanban unblock <id>`, which also grants a fresh
retry budget. This usually means
the model wrote a plain-text answer and exited without using the Kanban tool
surface.

The lifecycle plus the load-bearing reference details (workspace kinds, deliverable `artifacts`, claiming created cards) ship in that system-prompt block, so every worker has them regardless of which agent it runs under — no per-agent skill setup required.

**Worker session names.** A worker's session is titled after its card (`Fix the swap modal`, or `Kanban task <id>` when the board row can't be read) at spawn, so `hermes sessions` and session search show the card, not a model's guess. Workers never make the auxiliary `title_generation` model call that names interactive sessions; a manual `/title` in a worker session still wins.

### Pinning extra skills to a specific task

Sometimes a single task needs specialist context the assignee agent doesn't carry by default — a translation job that needs the `translation` skill, a review task that needs `requesting-code-review`, a security audit that needs `security-pr-audit`. Rather than editing the assignee's agent every time, attach the skills directly to the task.

**From an orchestrator agent** (the usual case — one agent routing work to another), use the `kanban_create` tool's `skills` array:

```
kanban_create(
    title="translate README to Japanese",
    assignee="linguist",
    skills=["translation"],
)

kanban_create(
    title="audit auth flow",
    assignee="reviewer",
    skills=["security-pr-audit", "requesting-code-review"],
)
```

**From a human (CLI / slash command)**, repeat `--skill` for each one:

```bash
hermes kanban create "translate README to Japanese" \
    --assignee linguist \
    --skill translation

hermes kanban create "audit auth flow" \
    --assignee reviewer \
    --skill security-pr-audit \
    --skill requesting-code-review
```

**From the dashboard**, type the skills comma-separated into the **skills** field of the create-task dialog.

The dispatcher emits one `--skills <name>` flag per skill listed, so the worker spawns with all of them loaded on top of the auto-injected kanban guidance. The skill names must match skills that are actually installed on the assignee's agent (run `hermes skills list` to see what's available); there's no runtime install.

### Per-task model override

Pin a task's worker to a specific model (and optionally provider), independent of the assignee agent's default:

```bash
# At creation
hermes kanban create "hard refactor" --assignee coder \
    --model claude-opus-4.6 --provider anthropic

# Or later — takes effect on the next dispatch
hermes kanban set-model t_abcd claude-opus-4.6 --provider anthropic
hermes kanban set-model t_abcd none    # clear the override
```

The dispatcher spawns the worker with the pinned model (`--provider <name>` is passed when set; `--provider` requires a model). The dashboard's per-task model dropdown drives the same `model_override` field. With no override, the worker uses its agent's configured model.

### Per-task reasoning effort

Pin the worker's reasoning depth independently of its model. From an orchestrator agent, pass `reasoning_effort` to `kanban_create`:

```
kanban_create(
    title="review migration safety",
    assignee="reviewer",
    reasoning_effort="high",
)
```

From the CLI, use `--reasoning`:

```bash
hermes kanban create "review migration safety" \
    --assignee reviewer \
    --reasoning high

# Disable reasoning for a mechanical task.
hermes kanban create "format generated files" \
    --assignee formatter \
    --reasoning none
```

Accepted levels are `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, and `ultra`. `none` is a stored override that disables reasoning; it does not mean “clear.” Omit the option or tool argument (or pass an empty tool value) to store `null` and inherit the assignee profile's default. Invalid values fail task creation instead of silently inheriting. `hermes kanban show <task-id>` and the JSON forms of `create`, `list`, and `show` expose the stored `reasoning_effort`; text output displays `inherit` for `null`.

Change the depth on an existing task with `set-model` — it takes effect on the next dispatch:

```bash
hermes kanban set-model t_abcd --effort xhigh
hermes kanban set-model t_abcd --effort none     # thinking OFF (a real level, not a clear)
hermes kanban set-model t_abcd --clear-effort    # back to the profile's own setting
```

The dispatcher spawns the worker with `--reasoning <level>`, which overrides the profile's `agent.reasoning_effort` for that run only. The two knobs are deliberately independent: `set-model <id> --effort xhigh` leaves an existing model override untouched, and clearing the model (`set-model <id> none`) never resets the effort.

### Switching a running worker in place (`--live`)

Without a flag, `set-model` on a running card applies at the next dispatch. `--reclaim` makes it immediate, but it aborts the worker, and the next run starts a fresh session. `--live` switches the running worker **without aborting it**. The process, the conversation and the workspace all stay the same:

```bash
hermes kanban set-model t_abcd gpt-6-luna-900k --provider openai-codex --live
hermes kanban set-model t_abcd --effort xhigh --live      # effort only
```

- The route is written to the card as usual, with every gate (`--allow-flagship`, `--pin-sub`, aliases). In the same transaction a `route_changed` event is recorded on the card's live run. The receipt shows `applies=live(run N)`. A card that is not running just gets the next-dispatch write.
- The worker checks for the event before each provider call and switches at the next one. It re-applies the flagship and pin gates, then calls the same in-place swap `/model` uses. The board records `route_switched {from, to, iteration}`, or `route_switch_refused {reason}` when a gate or credential resolution refuses the switch. The worker then stays on its old route.
- Cost: a model or provider change means one cold-cache call on the new provider, and the next call is warm again. Switching back to a provider whose prefix is still cached is a hit. Cross-vendor tool history (Claude ↔ Codex) carries over. An effort-only change keeps the same client, model and system prompt; only the request's reasoning parameter changes.
- A long-running tool call delays the switch until it returns.
- Only the fields a `--live` write names go live: an effort-only `--live` never activates a model written earlier without `--live`. Repeating a refused `--live` request retries it.
- Workers on the `codex_app_server` runtime cannot switch in place. For those runs the receipt says `applies=next-dispatch` and any pending live request is recorded as `route_switch_refused`; use `--reclaim`.
- Clears are refused with `--live` (`none`, `--clear-effort`), because a clear resolves through lane overrides at dispatch time. `--live` cannot be combined with `--reclaim`. A live switch goes straight to the route you name, and the dispatcher's capped-pool fallback does not run. Use `--reclaim` if you want the dispatcher to place the card.

Design and measured costs: `docs/specs/kanban-set-model-live.md`.

### Pinning a kanban card/worker: provider, model, effort

This is the canonical reference for routing one card's worker. Any card can be pinned to any provider + model + effort; it is a supported operator capability, not a workaround. Workers ride the pool providers (`claude-bpr` / `claude-apr`) by default, and a pin to ONE Claude subscription needs a stated reason.

```bash
hermes kanban set-model <card> --model M --provider P --effort L \
    [--pin-sub "<reason>"] [--pin-sub-fallback] \
    [--allow-flagship "<reason>"] [--reclaim]
```

| Flag | What it does |
|---|---|
| `--model M` (or last positional) | Model the worker spawns with (`-m M`). `none` clears the model + provider override. |
| `--provider P` | Provider the model belongs to (`--provider P`). Requires a model; cleared with it. |
| `--effort L` / `--clear-effort` | Reasoning effort (`--reasoning L`): `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, `ultra`. Independent of the model (see [per-task reasoning effort](#per-task-reasoning-effort)). |
| `--pin-sub "<reason>"` | Required when `P` is a single sub: every lane the lane record (`lane-names.json`) gives one seat, i.e. a name with an `x` face and a seat, such as `claude-bpx-N`, `claude-apx-N`, `claude-alx-N`, `claude-btpx-N`, `claude-dtlx-N`, `claude-clx-N` or `claude-elx-N`. Pools (`claude-alr`, `claude-bpr`, ...) do not take it. Records a `sub pin:` comment and a `[PIN P: reason]` badge. Without it a single-sub route is refused. The name without a seat (`claude-apx`, `claude-bpx`) is refused with or without it: use the pool, or add the seat. |
| `--pin-sub-fallback` | With `--pin-sub`: when the pinned sub is capped/cooling, ride its family pool (`bpx-N` → `claude-bpr`, `apx-N` → `claude-apr`) instead of waiting. |
| `--allow-flagship "<reason>"` | Required for flagship models (Fable/Astra, `kanban.banned_worker_model_substrings`). Recorded as a `flagship override:` comment. Alias `--firepower`. |
| `--reclaim` | Also abort a RUNNING worker so the next dispatch respawns it on the new route. Without it, a running worker keeps its old route until it finishes; the pin applies to the next run. |
| `--live` | Switch a RUNNING worker to the new route/effort at its next turn WITHOUT aborting it (same conversation and workspace). See [Switching a running worker in place](#switching-a-running-worker-in-place---live). Exclusive with `--reclaim`. |

`create` takes the same `--model/--provider/--reasoning/--pin-sub/--pin-sub-fallback/--allow-flagship` flags, and `lane-model set <provider>/<model> --ttl … --reason … --pin-sub "<reason>"` pins a whole lane (time-boxed). Examples:

```bash
hermes kanban set-model t_abcd --provider claude-bpx-24 --model claude-fable-5-1 \
    --effort xhigh --allow-flagship "Ace asked for Fable" --pin-sub "idle sub, full bars"
hermes kanban create "hard refactor" --assignee coder \
    --provider claude-bpx-24 --model claude-opus-5-5 --pin-sub "reason"
hermes kanban lane-model set claude-bpx-24/claude-opus-5-5 --ttl 2h \
    --reason "burst" --pin-sub "reason"
hermes kanban pins                    # every live pin (cards + lanes), with age
hermes kanban pins --stale-hours 24   # exits 1 if a card pin is older (daily lint)
```

**What `--reclaim` does to context.** Reclaim terminates the running worker and closes its run with outcome `reclaimed`. The NEXT run is a fresh agent session on the new route. It is seeded from the card's worker context and the same workspace/branch. That context is **bounded** (`build_task_context` in `kanban_db.py`): the card body is truncated to 8 KB, only the newest 30 comments are included and each is truncated to 2 KB, and only the 10 most recent prior runs are shown, with each summary/metadata field truncated to 4 KB. Older or longer material is silently dropped from the fresh worker's view. The in-flight conversation is **not** carried over: anything the old worker had only in its head is lost. So before reclaiming a card mid-task, post a **short, recent** checkpoint comment (under 2 KB, via `kanban_comment` / `hermes kanban comment`) with what has been done and what is next. Restate any essential instruction that lives only in an old or long comment. To change the route and keep the conversation, use `--live` instead.

**Rules for single-sub pins:**

- Without `--pin-sub`, a single-sub route is refused (the refusal names the pool and the flag).
- The pre-rename aliases (`claude-api-proxy`, `claude-proxy`, `claude-subscription-proxy`, `claude-bridge`, `-fN` / `-failoverN` / `-fallbackN`) are refused even with `--pin-sub`. Use the real provider name.
- The sub must be `enabled: true` in the usage registry (`~/.hermes/config/usage-registry.json`, the same file the relay pool loads); an unreadable registry fails closed. `claude-apx-N` is also refused while the sub is in burn-in, because apx is off during burn-in. `claude-bpx-N` serves burn-in subs.
- Sub 0 (`claude-apx-0` / `claude-bpx-0`, Ace's own Max 20x) is pinnable with the same flag, as a **last resort**: only when Ace asks, or when every other sub is capped. Its protection is on the pool side, not here. The registry reserves it out of every pool (`pool_enabled: false`, `pool_lb_exclude: true`), so no worker reaches it without an explicit pin.
- The whole route is pinned. Provider, model and effort all travel to the worker as `-m <model> --provider claude-bpx-N --reasoning <level>`. A later `set-model` without `--pin-sub` (or `edit --model`) clears the pin.
- A pin skips the pool but still passes every governor. The dispatch load gate, the flagship gate and the pinned sub's own health all apply. Sub health covers box usage cap, credential cooldown and rate-limit circuit. When the pinned sub is capped, the card **waits** (`pin_fallback=wait`). It never drifts onto the profile's fallback ladder unless `--pin-sub-fallback` is set.
- No gateway restart is needed: the dispatcher reads the pin on its next tick.

**Seeing a pin.** `show` / `list` print `[PIN claude-bpx-N: <reason>]`; `kanban show --json` carries `model_override`, `provider_override`, `reasoning_effort`, `pin_sub_reason`, `pin_sub_fallback`. Each pin writes a `sub pin:` audit comment. The dispatcher route line reads `route=claude-bpx-N/<model> source=pin` (`source=pin(lane-override(...))` for a lane pin), and the run's `spawned` event records the relay pool it was charged to, e.g. `spawned {"pid": 3203, "pool": "sub-vps-24"}` for a pin to `claude-bpx-24` versus `"pool": "claude-bpr"` for a pooled worker. Verified live 2026-09-27: t_887f9584 pinned to `claude-bpx-24` / Fable / `high` with `--pin-sub` dispatched on `sub-vps-24` with no gateway restart.

**Why a reason is required (don't re-ban pins).** Fork PR #1116 (2026-09-26) refused every single-sub route after cards and lanes pinned to `claude-apx-0` put workers on Ace's personal sub. That sub was reachable under the alias `claude-api-proxy`. The result was 95× 429 plus 46× 401 in one day. The real hole was an *undeclared* route onto sub 0 hidden behind an alias, not pinning itself. So the aliases stay refused, sub 0 is reserved out of the pools, and a deliberate pin is allowed again with a logged reason (#1317 spec, #1318 implementation). Do not reintroduce a blanket "workers never pin" rule.

### Cards worked by another coding harness (foreign lanes)

A card can be worked by a coding harness other than Hermes. The assignee picks the harness. A lane runner script hands the card to the harness in the card's worktree, then checks the result itself (it reruns the card's test command, reads the diff, and reads the served model from the harness's own log) and writes the board. On a profile that sets `foreign_lane.worker_command` the dispatcher runs that script directly, with no LLM in between; on a profile without it, a thin Hermes shim profile claims the card like any worker and calls the script. The operator runbook is the fleet skill `kanban-foreign-lane`; this section is the short version.

| Assignee | Harness | Runner | Brain | State (2026-09-29, 03:50 PT) |
|---|---|---|---|---|
| `cc-worker` | Claude Code, the interactive TUI (`claude-code-tui`) | native `worker_command`, no shim | `cpr-cli` (a pool-picked Claude sub) | Live. The TUI has been the default since 08:25 PT on 09-28 (t_ee57a556); the native runner since 23:54 PT (t_ff056214). |
| `codex-worker` | `codex exec` | native `worker_command`, no shim | `bpr` (Claude through the bridge) | End-to-end green on `bpr` (t_8371a38c). Native smoke card t_202cadb6 passed on Haiku. The board-verb deny hook runs inside Codex (t_603b76f3), and Codex can commit in a card-owned checkout (t_3165f60c). |
| `opencode-worker` | OpenCode | LLM shim | `cliproxy:gpt-6-luna` | Live (t_e2f3590d). |
| `pi-worker` | Pi | LLM shim | `cliproxy:gpt-6-luna` | Live (t_a1c6bc3d). |

A foreign-lane card may name one test command in its body, as a single line ``Test command: `<cmd>` ``; the lane then runs it after the harness. Its workspace must be a git worktree on the card's branch, or the body must have a `Repo: owner/name` line for the lane to clone. `foreign_lane.require_tests_cmd: true` makes the native runner block a card that names no test command, as it did before.

**Model and effort.** `set-model` works on these cards the same way, with three differences:

- One model and one effort per card. The harness runs what the card says, and so does the shim on a profile that still has one. The effort reaches Claude Code as its own `--effort` flag. With no card effort the harness runs `medium`.
- `max` and `xhigh` run only when an operator profile (`default`, `apollo` or `aegis`) set that effort on the card. The receipt names who, in `effort_unlocked_by`. From anywhere else the card blocks `effort_not_allowed`.
- The runner checks the model against the harness's allowlist (`harness-models.yaml` in the skill) when the card starts, not when you run `set-model`. A typo blocks the card within seconds with `model_not_servable`. The Claude Code lists hold every Anthropic id that models.dev prices, and a test fails if models.dev adds one the list lacks (t_9a46fea5).
- Each harness gets the effort its own way: Claude Code `--effort`, Codex `-c model_reasoning_effort=...`, and OpenCode or Pi on a `cliproxy:<model>` brain as the model suffix `<model>(<effort>)`. When a harness has no way to take it, the receipt says so in `brain_notes`.
- The profile default on `cc-worker` and `codex-worker` is `claude-sonnet-5-5`, a test setting (Ace, 00:20 PT on 2026-09-29). It replaced Haiku 4.5 because Haiku cost more per card on the Q14 matrix: 18 requests against 5, $0.187 against $0.097 median list-$, 99.5 s against 31.5 s (t_b9b19c02). Price per token is not cost per task. The production model is ruled (`claude-opus-5-5`, effort medium, on `claude-bpr`) and switches in once the lanes are proven reliable.

```bash
hermes kanban set-model t_abcd claude-sonnet-5 --effort high     # the harness (and the shim, if any)
hermes kanban set-model t_abcd --provider claude-bpx-6 --model claude-haiku-4-5 \
    --pin-sub "benchmark on one sub"                              # one sub: brain cpx-cli:6
```

The run's metadata (`hermes kanban show <id> --json`, `runs[-1].metadata`) carries the receipt: `model` and `model_source` (card, lane, profile or delegation), `effort` and `effort_source`, `served_model` (what the harness log says ran), and for the TUI `drive: tui` and `entrypoint: cli`. If the post-run scan finds a secret-shaped string in the harness's session file, the file is moved to a private quarantine folder and the receipt's `session_quarantine` records where, with the byte offsets of each hit but never the text (t_f3462ef9). Every receipt is also collected into the `harness_receipts` table in `kanban.db`; `python3 scripts/harness-receipts.py stats` in the skill prints pass rate, median times and list-$ per harness and model (t_439ed2c3).

**Billing.** On a Claude subscription the interactive TUI draws about half the headless rate. The measured figures are 0.50x against `claude -p` (t_da5d8919), and 0.52x in production with the shim's own turns counted, 0.42x with them subtracted (t_b54c8715). The cron job `cc-worker-receipt-watch` checks every new receipt every 10 minutes. It pages #alerts if a cc-worker receipt leaves the interactive class, and, for codex-worker, opencode-worker and pi-worker, if the served model is missing or wrong, the shim's test run disagrees with the harness, or the leak scan found anything (t_a8f139e0). It prints nothing while all receipts are green. On a ChatGPT subscription the Codex TUI and `codex exec` draw the same rate (0.97x to 1.02x, t_bf914621), so `codex-worker` stays on `codex exec`.

**The native runner (`worker_command`), live.** Deployed in the restart window at 23:34 PT on 2026-09-28 (t_62c56e2a) and set on `cc-worker` and `codex-worker` at 23:54 PT (t_ff056214). With the key set, the dispatcher spawns `kanban_native_worker`, which runs the lane script with the card's `{task_id}`, `{workspace}` and `{tests_cmd}`, heartbeats every 120 s, and makes the receipt's own board call. A lane that exits without a receipt blocks the card. The key is read per spawn, so deleting it is the rollback and needs no restart. Measured on three real cards: median card $0.254 with no shim cost, against $0.369 for the last 18 shim-era cards, where the shim was 61.5 percent of the dollars (t_ff056214).

```yaml
foreign_lane:
  worker_command: [/usr/bin/python3, <skill>/scripts/run_lane_tui.py,
                   --task-id, "{task_id}", --workspace, "{workspace}", --tests-cmd, "{tests_cmd}"]
```

`foreign_lane.pool_host: true` lets the dispatcher place a `worker_command` profile's cards on a pool host; without it they always run on the dispatcher's machine. The runner stays here as the worker process. It runs `worker_command` once with `--export-job`, sends the JSON line that prints to the same script on the host (its copy under `~/.hermes-worker/skills-shared`, called with `--job`), and makes the board call from the receipt that comes back. A lost connection writes nothing to the board, and the dispatcher retries the card.

`foreign_lane.shim_model_cap` (t_ba8e22f6, also deployed) keeps a shim on a cheaper model when a card is pinned to Opus. It matters only on profiles that still run a shim.

**Board status audit (Q15 = B).** Since the same restart window, `kanban.db` records every task status change in `task_status_audit`, stamped with the writing process (`kanban_db:<pid>`; a raw sqlite3 write shows as `unknown`). The lane runner reads the rows for its card, and any change it did not make blocks the card, even one restored before the run ended. That closed the last board-write arm on OpenCode and Pi: both rerun cards blocked (t_8ee219f5).

**TUI slots per sub.** At most `TUI_SLOTS_PER_SUB` (default 6) interactive Claude Code sessions run on one sub at a time; the 7th waits for a free slot. The cap lives in the shared genuine-local CLI script, not in the dispatcher (t_fbd51223).

### Cost strategy: frontier orchestrator, inexpensive workers

Kanban's per-agent configs make the planner/worker cost split natural. Decomposing a project into well-scoped cards takes frontier-level judgment; executing a card that already carries a clear goal, context, and handoff evidence usually doesn't — and the workers are where the vast majority of tokens are spent, so the worker model is where the cost lives. Run your orchestrator/dispatcher agent on a frontier model and point worker agents at inexpensive models. Each agent has its own `config.yaml` under `~/.hermes/profiles/<name>/`, and the dispatcher injects the agent-scoped `HERMES_HOME` when it spawns `hermes -p <assignee>`, so each worker reads its own agent's model settings:

```yaml
# ~/.hermes/config.yaml (orchestrator / dispatcher profile)
model:
  default: "your-frontier-model"

# ~/.hermes/profiles/coder/config.yaml (worker profile)
model:
  default: "your-inexpensive-model"

# ~/.hermes/profiles/researcher/config.yaml (another worker profile)
model:
  default: "your-inexpensive-model"
```

For the occasional quality-sensitive card, pin just that task back to a stronger model with the [per-task model override](#per-task-model-override) (`--model`/`--provider` at create time, `hermes kanban set-model` later, or the dashboard's model dropdown) — no agent edits needed.

### Lifecycle plugin hooks

Board transitions fire [plugin hooks](./hooks.md#plugin-hooks): `kanban_task_claimed`, `kanban_task_completed`, and `kanban_task_blocked`, each carrying `task_id` and `profile_name`. Hooks fire **after** the board DB change commits, so callbacks always see durable state. Note the process split: `kanban_task_claimed` fires in the **dispatcher** process, while `kanban_task_completed`/`kanban_task_blocked` fire in the **worker** process — register the hook in the dispatcher agent to observe every transition centrally.

```python
def register(ctx):
    def on_blocked(task_id=None, profile_name=None, **kw):
        ctx.dispatch_tool("terminal", {"command": f"notify-send 'kanban blocked: {task_id}'"})
    ctx.register_hook("kanban_task_blocked", on_blocked)
```

### Goal-mode cards (`--goal`)

By default each worker gets **one shot** at its card — do the work, call `kanban_complete`/`kanban_block`, exit. Pass `--goal` (CLI) or `goal_mode=True` (the `kanban_create` tool / dashboard) to instead run that worker in a **goal loop**, the same Ralph-style engine behind the `/goal` slash command: after every turn an auxiliary judge checks the worker's output against the card's title + body (treated as the acceptance criteria), and if the work isn't done — and the turn budget remains — the worker keeps going **in the same session** until the judge agrees, the worker terminates the task itself, or the budget runs out (which **blocks** the card for human review rather than exiting silently). If the judge rules the goal **unachievable** as written, the card is blocked immediately with the judge's reason — an impossible card is never marked done, and `kanban complete` / `kanban request-review` on such a card are rejected with a pointer to `kanban block` or re-scoping.

```bash
hermes kanban create "Translate the docs site to French" \
    --body "Acceptance: every page translated, no English left, links intact." \
    --assignee linguist \
    --goal \
    --goal-max-turns 15      # optional; default 20
```

Use it for open-ended, multi-step, or "keep going until X is true" cards. Skip it for cheap one-shot work — the per-turn judge overhead isn't worth it, and the dispatcher's existing retry/circuit-breaker already handles transient worker failures. The judge is only as good as your goal text, so write the body as **explicit acceptance criteria**.

The judge gate on `kanban complete` / `kanban request-review` (and the matching `kanban_complete` / `kanban_request_review` tools) only rejects on a **real verdict**. If the judge call itself fails — relay error, auth, timeout — the handoff is allowed and a `goal judge unreachable … allowing lifecycle handoff` warning lands in the log, so an unreachable judge never blocks a human approval. The headless CLI gate sends the same per-task relay-affinity key (`kanban:<task-id>`) as `specify`/`decompose`, so relays that require a session key accept the judge request.

A goal-mode worker's **Worker log** (dashboard drawer, `hermes kanban log <id>`) carries the same live tool feed as any other worker's, plus one `kanban goal loop: turn N/M verdict=…` line per judged turn, so you can follow what the loop is doing while the card is running.

:::note[Goal-mode cards borrow the `/goal` engine — they don't connect to it]
`--goal` runs the continuation loop *inside that one card's worker session*. It shares the engine with the [`/goal` slash command](./goals), not the state: setting a `/goal` in a chat session never creates, claims, or moves a kanban card, and a goal-mode card's loop is invisible to any chat session's `/goal status`. If you want this conversation to keep iterating, use [`/goal`](./goals); if you want work on the board, create a card.
:::

### How the orchestrator behaves

A **well-behaved orchestrator does not do the work itself.** It decomposes the user's goal into tasks, links them, assigns each to one of the agents you've set up, and steps back. The orchestrator guidance — anti-temptation rules, a Step-0 agent-discovery prompt (the dispatcher silently fails on unknown assignee names, so the orchestrator must ground every card in agents that actually exist on your machine), and a decomposition playbook keyed on `kanban_create` / `kanban_link` / `kanban_comment` — is injected into the worker's system prompt automatically; there is nothing to install.

A canonical orchestrator turn (two parallel researchers handing off to a writer):

```
# Goal from user: "draft a launch post on the ICP funding landscape"
kanban_create(title="research ICP funding, NA angle",  assignee="researcher-a", body="…")  # → t_r1
kanban_create(title="research ICP funding, EU angle",  assignee="researcher-b", body="…")  # → t_r2
kanban_create(
    title="synthesize ICP funding research into launch post draft",
    assignee="writer",
    parents=["t_r1", "t_r2"],        # promoted to 'ready' when both researchers complete
    body="one-pager, neutral tone, cite sources inline",
)                                     # → t_w1
# Optional: add cross-cutting deps discovered later without re-creating tasks
kanban_link(parent_id="t_r1", child_id="t_followup")
kanban_complete(
    summary="decomposed into 2 parallel research tasks → 1 synthesis task; writer starts when both researchers finish",
)
```

The orchestrator guidance ships in the worker's system prompt automatically — there is nothing to install or sync per agent.

**Decide before you fan out.** Design decisions belong to the orchestrator, not to the workers. If two parallel cards would each have to pick the same thing — a naming scheme, a schema, a file format, an API shape — the orchestrator decides it once and stamps the decision into **both** card bodies. Workers cannot see sibling cards, so every child card body must carry every decision it depends on. Example: for the parallel cards "build the exporter" and "build the importer", don't let each worker invent its own file format — pick one up front (say, newline-delimited JSON with a `version` field) and write it into both bodies, or the two halves will never round-trip.

For best results, pair it with an agent whose toolsets are restricted to board operations (`kanban`, `gateway`, `memory`) so the orchestrator literally cannot execute implementation tasks even if it tries.

## Dashboard (GUI)

The `/kanban` CLI and slash command are enough to run the board headlessly, but a visual board is often the right interface for humans-in-the-loop: triage, cross-agent supervision, reading comment threads, and dragging cards between columns. Hermes ships this as a **bundled dashboard plugin** at `plugins/kanban/` — not a core feature, not a separate service — following the model laid out in [Extending the Dashboard](./extending-the-dashboard).

Open it with:

```bash
hermes kanban init      # one-time: create kanban.db if not already present
hermes dashboard        # "Kanban" tab appears in the nav, after "Skills"
```

### What the plugin gives you

- A **Kanban** tab showing one column per status: `triage`, `todo`, `ready`, `running`, `blocked`, `done` (plus `archived` when the toggle is on).
  - Queue columns list cards in dispatch order (priority, then oldest first — top card spawns next). The `done` column is history and lists newest-completed first; `hermes kanban list --status done --sort completed-desc` gives the same order on the CLI.
  - `triage` is the parking column for rough ideas. By default (`kanban.auto_decompose: true`), the dispatcher auto-runs the **decomposer** on tasks that land here. The built-in decomposer uses the `auxiliary.kanban_decomposer` model path, reads your agent roster (with descriptions), and fans the task out into a small graph of child tasks routed to the best-fit specialists. The original task stays alive as the parent of every child so its assignee (`kanban.orchestrator_profile`, else the assignee the task already had, else the active default agent) wakes back up to judge completion when everything finishes. Flip the **Orchestration: Auto/Manual** pill at the top of the page (emerald = Auto, muted gray = Manual), or by editing `config.yaml` directly. Both modes coexist with `hermes kanban specify` - that's still available as a single-task spec rewrite when you don't want fan-out.
- Cards show the task id, title, priority badge, tenant tag, assigned agent, comment/link counts, a **progress pill** (`N/M` children done when the task has dependents), and "created N ago". A per-card checkbox enables multi-select.
- **Per-agent lanes inside Running** — toolbar checkbox toggles sub-grouping of the Running column by assignee.
- **Live updates via WebSocket** — the plugin tails the append-only `task_events` table on a short poll interval; the board reflects changes the instant any agent (CLI, gateway, or another dashboard tab) acts. Reloads are debounced so a burst of events triggers a single refetch.
- **Drag-drop** cards between columns to change status. The drop sends `PATCH /api/plugins/kanban/tasks/:id` which routes through the same `kanban_db` code the CLI uses — the three surfaces can never drift. Moves into destructive statuses (`done`, `archived`, `blocked`) prompt for confirmation. Touch devices use a pointer-based fallback so the board is usable from a tablet.
- **Create-task dialog** — click `+` on any column header to open a modal with labeled fields: title, assignee, priority, skills, workspace kind/path (seeded from the board's project directory; per-task override), goal mode, and (optionally) a parent task from a dropdown over every existing task. Press Enter to create the task, Shift+Enter to insert a newline in the title field, or Escape to cancel. Creating from the Triage column automatically parks the new task in triage.
- **Multi-select with bulk actions** — shift/ctrl-click a card or tick its checkbox to add it to the selection. A bulk action bar appears at the top with batch status transitions, archive, and reassign (by agent dropdown, or "(unassign)"). Destructive batches confirm first. Per-id partial failures are reported without aborting the rest.
- **Click a card** (without shift/ctrl) to open a side drawer (Escape or click-outside closes) with:
  - **Editable title** — click the heading to rename.
  - **Editable assignee / priority** — click the meta row to rewrite.
  - **Editable description** — markdown-rendered by default (headings, bold, italic, inline code, fenced code, `http(s)` / `mailto:` links, bullet lists), with an "edit" button that swaps in a textarea. Markdown rendering is a tiny, XSS-safe renderer — every substitution runs on HTML-escaped input, only `http(s)` / `mailto:` links pass through, and `target="_blank"` + `rel="noopener noreferrer"` are always set.
  - **Dependency editor** — chip list of parents and children, each with an `×` to unlink, plus dropdowns over every other task to add a new parent or child. Cycle attempts are rejected server-side with a clear message.
  - **Status action row** (→ triage / → ready / → running / block / unblock / complete / archive) with confirm prompts for destructive transitions. For cards in the **Triage** column the row also exposes two LLM-driven actions: **⚗ Decompose** fans the task out into a graph of child tasks routed to specialist agents by description, and **✨ Specify** does a single-task spec rewrite. Decompose falls back to specify-style promotion when the LLM decides the task doesn't benefit from fan-out, so it's a strict superset. Both are reachable from the CLI (`hermes kanban decompose <id>` / `specify <id>` / `--all`), from any gateway platform (`/kanban decompose <id>`), and programmatically via `POST /api/plugins/kanban/tasks/:id/decompose` and `…/specify`. Configure the models under `auxiliary.kanban_decomposer` and `auxiliary.triage_specifier` in `config.yaml`.
  - Result section (also markdown-rendered), comment thread with Enter-to-submit, the last 20 events.
- **Toolbar filters** — free-text search, tenant dropdown (defaults to `dashboard.kanban.default_tenant` from `config.yaml`), assignee dropdown, "show archived" toggle, "lanes by agent" toggle, and a **Nudge dispatcher** button so you don't have to wait for the next 60 s tick.

Visually the target is the familiar Linear / Fusion layout: dark theme, column headers with counts, coloured status dots, pill chips for priority and tenant. The plugin reads only theme CSS vars (`--color-*`, `--radius`, `--font-mono`, ...), so it reskins automatically with whichever dashboard theme is active.

### Auto vs Manual orchestration

The kanban board has two ways to handle a task you drop into the Triage column:

**Auto (default)** — `kanban.auto_decompose: true`. The gateway-embedded dispatcher runs the **decomposer** on each tick, capped by `kanban.auto_decompose_per_tick` (default 3 tasks per tick) so a bulk-load of triage tasks doesn't burst-spend the auxiliary LLM. The decomposer uses the built-in decomposition prompt plus the `auxiliary.kanban_decomposer` model path, reads your installed agents + their descriptions, and asks the LLM to produce a JSON task graph: which tasks to spawn, who they go to, and which depend on which. The original triage task becomes the parent of every leaf in the graph, so it stays alive until the whole graph completes - and then promotes back to `ready` so its assignee (`kanban.orchestrator_profile`, else the assignee the task already had, else the active default agent) can judge completion and add more tasks if the work isn't done. This is the "drop a one-liner, walk away" flow.

A completed built-in fan-out is recorded atomically with its child graph. Moving
that root back to Triage does not create another graph; ordinary prerequisite
links do not prevent a task's first decomposition. The completion marker survives
event retention until the task is deleted. This is not semantic deduplication of
independently created manual graphs, nor a repair for previously pruned history.

When a new task omits its tenant, creation inherits the first nonempty tenant
among its parents, in supplied order. An explicit tenant (including the worker's
active tenant passed by tools) wins. Boards remain the hard isolation boundary.

**Manual** — `kanban.auto_decompose: false`. Triage tasks stay in triage until you act. Click the **⚗ Decompose** button on a card, run `hermes kanban decompose <id>` (or `--all`), or use `/kanban decompose <id>` from a chat. This matches the pre-decomposer behavior of the board, useful when you want full control over what runs when.

**Important boundary:** Manual mode disables only the built-in Triage decomposer. It does not prevent an agent from calling `kanban_create`, and it does not disable creator-session wake-ups. With `kanban.auto_subscribe_on_create: true`, a task's terminal event resumes the originating agent with a synthetic status turn so it can inspect the handoff and decide whether genuinely new follow-up work is needed. Set `auto_subscribe_on_create: false` when task completion should remain passive. For provenance, built-in decomposer children use `created_by=auto-decomposer`; tasks created by a resumed agent carry that agent name instead.

Flip between the two modes from the **Orchestration: Auto/Manual** pill at the top of the kanban page (emerald = Auto, muted gray = Manual), or by editing `config.yaml` directly. Both modes coexist with `hermes kanban specify` — that's still available as a single-task spec rewrite when you don't want fan-out.

The decomposer's routing decisions depend on agent descriptions, which is a per-agent labeling primitive you set with `hermes profile create --description "..."`, `hermes profile describe <name> --text "..."`, `hermes profile describe <name> --auto` (LLM-generates from the agent's installed skills + model), or the dashboard's per-agent editor in the expanded **Orchestration settings** panel. Agents without a description still appear in the roster — they're routable by name, just less precisely. The decomposer NEVER lands a child task with `assignee=None`: when the LLM picks an unknown agent, the child gets routed to `kanban.default_assignee`, else the root task's assignee (if it names an existing agent), else the active default agent.

`kanban.orchestrator_profile` does not load that agent's prompt, skills, or custom logic into the decomposition call. It controls who owns the root/orchestration task after fan-out. To change the decomposer's model/provider, configure `auxiliary.kanban_decomposer`. To use an agent's custom task-splitting logic instead of the built-in decomposer, switch to Manual mode and have that agent create or decompose tasks explicitly.

Config knobs (all under `kanban:` in `~/.hermes/config.yaml`):

| Key | Default | Purpose |
|---|---|---|
| `auto_decompose` | `true` | Dispatcher auto-runs the built-in decomposer for Triage tasks every tick. It does not gate agent-driven `kanban_create` calls or creator wake turns. |
| `auto_decompose_per_tick` | `3` | Cap on decompositions per dispatcher tick. Excess defers to the next tick. |
| `orchestrator_profile` | `""` | Agent assigned to the root/orchestration task after decomposition. Empty = the root task keeps its own assignee, else the active default agent. |
| `orchestrator_guidance_gate` | `true` | Only a card that decomposes work gets the "Orchestrator mode" block in its worker prompt: one assigned to `orchestrator_profile`, one that loads the `kanban-orchestrator` skill, or one that says decompose in its title or body. `kanban.orchestrator_guidance_gate: false` gives it to every worker. |
| `closed_loadout` | `true` | Whether the card body line `loadout: closed` works. A card with that line starts its worker cut down, for a job that needs only the card and one repository (a PR review, a fix with a failing test): the `kanban-worker-closed` skill replaces `kanban-worker`, and only the `file`, `terminal`, `code_execution` and board tools stay, so the skills index, memory (`MEMORY.md`, `USER.md` and the memory provider), `skills.auto_load`, web and browser tools are not in the prompt. SOUL.md, the task protocol, the card's own `skills`, hooks and command approval do not change. A card without the line is not affected. `false` ignores the line. It is also ignored, with a warning in the dispatcher log, when the worker could not load `kanban-worker-closed`: the profile lacks or disables it, or the card's loop runs on a pool host and the skill is not in a shared skill directory the hosts mirror. Limits: install `kanban-worker-closed` next to `kanban-worker`, once, and for the worker's operating system. A copy limited to another system, or two copies, is not detected and the worker exits at start; in a profile without `kanban-worker`, a card whose own `skills` are all missing is blocked, not started. Set `kanban.closed_loadout` in the root `config.yaml`; read at every spawn. |
| `clone_skills_shared` | `true` | `hermes kanban clone` of `hermes-home` also clones `hermes-skills` at `skills-shared/` inside it, because `hermes-home` tests read files there and the repository does not track them. Not done with `--no-checkout` or `--sparse`, or when the checked-out commit has its own `skills-shared`. Other repositories are not affected. Set `kanban.clone_skills_shared: false` in the host's root `config.yaml` to turn it off; read at every clone. |
| `clone_browsers` | `true` | `hermes kanban clone` of `hermes-home` also places `scripts/browsers`, `scripts/browsers-gw` and `fleet/browsers` from `hermes-browsers`, at the commit `config/hermes-browsers.pin` names, because `hermes-home` tests import them and the repository does not track them. They are plain files that git ignores: make changes to them in a `hermes-browsers` clone. Not done when the checked-out commit has no pin file or has one of the three itself. Set `kanban.clone_browsers: false` in the host's root `config.yaml` to turn it off; read at every clone. |
| `default_assignee` | `""` | Where a child task lands when the LLM picks an unknown agent. Empty = fall back to the root task's assignee, else the active default. |
| `auto_subscribe_on_create` | `true` | When `kanban_create` runs inside a persistent gateway/TUI session, terminal events resume that originating agent with a synthetic status turn. Set to `false` for passive completion or to require explicit `kanban_notify-subscribe` calls. Independent of `auto_decompose`. |
| `cli_auto_subscribe` | `false` | Same auto-subscribe, but for `hermes kanban create` run on the CLI. Off by default because scripts and cron jobs also drive the CLI. When on, only a create carrying a full gateway session identity (`HERMES_SESSION_PLATFORM` + `HERMES_SESSION_CHAT_ID`, which the gateway exports into terminal subprocesses) subscribes; a bare CLI/cron/script create stays silent either way. |
| `auto_subscribe_redirect_chats` | `{}` | `{chat_id: chat_id}` map for new CLI and agent-tool create subscriptions, including the boomerang home fallback. A listed chat is redirected within the same platform and workspace/guild; an empty value skips that new subscription. Explicit subscriptions, home takeovers, gateway slash-command subscriptions and inherited rows are not rewritten. An inherited row can take precedence over the redirected target; migrate legacy parent rows before retiring an existing route sweep. |
| `notify_in_gateway` | `true` | Poll and deliver Kanban subscriptions from this gateway. Set to `false` on agents that own no notification subscriptions to stop the idle five-second notifier poll. Independent of `dispatch_in_gateway`; non-dispatch gateways may still own agent-specific delivery adapters. |
| `done_sub_retention_days` | `30` | Notify subscriptions survive `done` (reopen-safe) and are removed on `archived`. The notifier GC purges subscriptions whose task has been `done` or `blocked` with no new events for this many days, bounding sub-table growth on boards that never archive. `0` disables the sweep. |
| `lifecycle_channel` | `""` | `platform:chat_id` that receives the notifier's done / ready-for-review / blocked lines instead of the subscriber's chat (e.g. a log channel). The subscriber's agent is still woken. A `needs_input` block on a priority >= 100 card, failure lines, review change requests and triage routing stay in the subscriber's chat. Empty = unchanged. `file:<path>` (e.g. `file:state/kanban-lifecycle-digest.jsonl`, relative to `HERMES_HOME`) keeps them off chat: each line or digest is appended to that file as one JSON line `{ts, family, text}`. |
| `lifecycle_digest_seconds` | `1800` | With `lifecycle_channel` set: hold its lines and post them as ONE digest message (bounded to one Discord message; overflow folds into a "+N more" tally) once the oldest held line is this many seconds old (`14400` = one post per 4 h). A card that re-enters the same state several times in one window is one line, tagged `×N`. The subscriber's wake is not delayed. `0` = one post per line. |
| `lifecycle_route` | `"channel"` | With `lifecycle_channel` set: `channel` (default) sends every done / ready-for-review / blocked line to `lifecycle_channel`; review hand-offs still wake the owner and changes-requested stays in the subscriber's chat. `home` (opt-in) posts done / ready-for-review / blocked / changes-requested lines in the card's HOME chat (the origin chat of its home session); `lifecycle_channel` gets a line only when the card has no home (`[no-home]`) or the home cannot be reached (`[home-unreachable:<reason>]`). Re-home a card with `hermes kanban rehome <id> --session <sid>`. |
| `lifecycle_home_digest_seconds` | `120` | Fold home-chat lines into one post per home chat once the oldest is this old. `0` = one post per line. |
| `wake_owner_session` | `true` | A card event that needs its owner enqueues a handoff TURN into the card's home session when that session is live in an operator gateway: a `needs_input` block, a block whose reason names a time or precondition, a stalled/crashed/gave-up/timed-out worker, the last blocker of open children going done, or a review handback whose PR is red or dirty. One wake per card per 10 min; all cards due for one session go in one turn. The lifecycle line still posts. A card body line `wake: off` opts that card out. |
| `studio_load_wake_minutes` | `30` | Minutes a ready card may wait on the agent start line (`studio_load`, the host's run queue is too long for new agents) before its home session gets a turn naming the card, the wait, the gate's reason and the `hermes kanban admit` command, or, when the card's agent loop would run on the board's host, what moves it instead (for a card its body binds to the Studio: the body lines that let a pool host take it, then that command). During a hold that command starts only a card whose agent loop runs on a pool host; `--studio-loop` overrides that for a card that needs the board's host, but never a recording, an agent pause or any other hold. One tick wakes at most 3 chats, the longest-held card's first. Repeats at most every 2 h while the card is still held. `0` or `false` turns it off. Set `kanban.studio_load_wake_minutes` in the root `config.yaml`; read every dispatcher tick. |
| `worker_loop_default` | `"studio"` | Where a worker's agent loop runs when its card has no `loop:` line. `"studio"` runs it on the board's host. `"host"` runs it on the card's pool host, behind a small stub process on the board's host, when `state/loop-host-readiness.txt` under the kanban home (the saved output of the fleet's readiness check) lists that host as green in every column. After an update a host that does not have the new commit yet still counts, and its loop and stub both run the commit the board's host ran before that update; a host two updates behind does not count. A host that refuses a card's loop is left out for that card until the next update; once every such host the card can use has refused it, or none has taken it for `loop_host_fallback_minutes`, the loop runs on the board's host and the run's `loop_host_fallback` event gives the reason. A body line `loop: studio` or `loop: host` decides for one card; `loop: host` needs only a host that the file lists as holding the current commit's generation, or as green one deploy behind. A card whose provider does not log in with a variable of its profile's `.env` (OAuth, `auth.json`, a key command) keeps its loop on the board's host. A provider behind a loopback relay other than the one in the file's `Relay door asked` line runs only on the hosts its `Also answers: <port> (<name>) on <hosts>` line names; the file `state/loop-host-doors.off` under the kanban home turns those lines off. `hermes kanban create` warns when no green host serves the card's provider. The loop does not depend on the stub's ssh connection: when it drops, the stub connects again and the loop's board calls wait meanwhile (the run's `loop_host_reattached` event). Once the stub has proven nothing for 75 seconds the loop starts no new tool call until the stub is back; a call that waited is refused when the run ends or the call times out instead, never started late (except a call an `execute_code` script made, which can still start after that script timed out), and one that already runs goes on. After 15 minutes without its stub the loop ends its run: every process it started, then itself, and the run's `loop_host_lost` event says why; a loop that cannot (it is stopped or hangs) is killed with every process of its run by its supervisor 20 seconds later. The card's next run waits (`respawn_guarded: loop_host_stop_unconfirmed`, with the host, the run and the latest time) until one of three words is on every run of the card whose start went to a host, as `loop_host_ended`. `dead`: the host ended the run and proved that no process of it is left, as `proof: cgroup` (the connection's own cgroup is empty) `proof: reaper` (on a Linux host without such a cgroup: the loop's supervisor adopts every process of the run that loses its parent, and the kernel says it has none left) or `proof: scan` (no process of the account carries the run's name in its environment: macOS, or a supervisor that was killed); the stub asks for that when it is stopped, and the dispatcher asks every tick for a run whose stub died, however old the run, over at most eight connections at one time (the runs asked longest ago go first). It asks in the tick that finds the stub dead, which is at most one dispatcher cycle after the stub died, and takes the answer when that tick comes to the card, else on the next tick: it never waits for a host. Or `unreachable`: for 16 minutes of the board host's monotonic clock the host has answered nothing at all, and as long has passed since the stub was seen dead. Or `operator`: see below. No wall clock is compared. A host that answers and cannot prove the run dead is asked again every tick: the run's `loop_host_unproven` event says what it answered (`said`) and what to do on the host (`by_hand`), and the card's wait quotes both. One hour after the stub was seen dead the card is blocked (`needs_input`) with that question; `hermes kanban unblock --start-beside <run> <card>`, as the question names it, then starts the next run without the proof, also on the same host, and a proof that comes first unblocks the card itself. Any other unblock (the dashboard, an automatic retry, the wake of a scheduled card) is no answer, and the question is asked again. `hermes kanban claim` waits the same way. A start on a host first ends every older run of that card there and is refused while one cannot be proven dead, unless the operator let it start without that proof. The loop's output is kept on its host up to the first 32 MiB and the last 8 MiB, with a line that says how many bytes were dropped between them; a failed write of the run's files there (a full disk) ends the run, and the `loop_host_lost` event carries the reason as `fault`. A process that removed the run's name from its environment is not found by the scan alone. A run that was killed (a reclaim, a timeout, a lost connection) cannot send its session to the board's host itself: the run gets a `loop_host_transcript_owed` event, and the dispatcher fetches the session and the run's recorded turns (tokens and cost) from the pool host in the background and imports them into the profile's stores (`loop_host_transcript`: `home`, or `no store` for a run killed before it had one). Each start of a fetch, and why one failed, is a `loop_host_transcript_tried` event; one that fails is made again, later each time, for six days. No proof covers a job that another service started for a command (`systemd-run --user` without `--scope`, `docker`, `cron`): it outlives the run. The number of loops on pool hosts is not limited by a count: a pool host takes one while its own free CPU and RAM allow, and the small stub each one keeps on the board's host skips the agent start line (`studio_load`) while that host has more than 5 % of its memory free. The file `state/worker-loop-resources.off` brings back the old limit of 70 per board. While the line holds, such a card is offered only to the open pool hosts that can run its loop; with none it waits `no_loop_host (<host>: <why>; ...)`, which names the missing door when no pool host serves its provider, and no host is booked for it. A profile with `foreign_lane.worker_command` and `foreign_lane.pool_host: true` counts the same way on any pool host its card is placed on. A commit every loop must have (a security fix) goes in `state/loop-host-commit-floor`: `git -C <runtime tree> rev-parse <fix> > <kanban home>/state/loop-host-commit-floor` sets it, `rm` of the file unsets it. While it is set, a host whose commit does not contain that commit gets no loop, the hosts one deploy behind included; a file that cannot be read, or a commit the runtime tree does not know, leaves out only the hosts that are behind. Set `kanban.worker_loop_default` in the root `config.yaml`; read at every start. |
| `loop_host_fallback_minutes` | `10` | Minutes after a pool host refused a card's agent loop until, when no host has started it since, the loop runs on the board's host (and waits for `studio_load` like any such loop) until the next update. The run's `loop_host_fallback` event then says `no host took it within N min after a refusal by <hosts>`. `0` = right after the first refusal. Every run whose loop was asked for on a pool host and stayed on the board's host also has a `loop_stayed` event: `reason` (`no_door`, `no_login`, `no_table`, `not_green`, `refused`, `unplaced`, `card_line`, `no_stub`), `detail`, `provider`, `host` and the ready `hosts`. Set `kanban.loop_host_fallback_minutes` in the root `config.yaml`. |
| `wake_owner_profiles` | `["default", "aegis"]` | Gateway profiles whose sessions count as operator sessions for `wake_owner_session`. |

Cards opted into `boomerang_wake` route blocked events (including `needs_input`
and `capability`) through a bounded child assessment before waking the owner.
The child reads the block and probes its prerequisite; a label alone does not
establish that human input is needed. It may request the existing retry action
only with observed resolution evidence and existing authority. Restricted
`spend`, `outbound`, and `irreversible` cards can be assessed but cannot be
unblocked by this handler. Unresolved blocks, missing access, refused verdicts,
and exhausted attempts return to the owner for assessment, not directly to Ace.
The owner decides whether human input is required. The persisted claim spends
one attempt atomically; repeated blocks share the existing per-card retry budget
until completion/archive or explicit operator reset. Escalation handbacks are
persisted for delivery retries. No new privileged actions are granted.
If the owner cannot resolve to a supported chat origin (for example, an API or
CLI session), blocked events retain native subscription wake delivery instead
of being claimed by a child whose unresolved handback cannot be delivered.
Restriction-bearing title/body text is checked again atomically with unblock;
a concurrent edit refuses the retry and returns the obligation to the owner.

Operator rollout: merge and deploy through the normal runtime lane, then obtain
fresh per-instance approval before any gateway restart. Verify an opted-in
transient block is assessed without an owner turn, and an unresolved block
reaches its owner once. This is a live acceptance step, not proven by unit tests.
Rollback: use the existing boomerang-wake emergency stop file to restore direct
wake handling; alternatively revert the change through normal review/deployment.
Do not delete claims or retry state during rollback (that can replay events).

Routine completion turns are coalesced per home session. When a boomerang
child returns `complete` for a worker's `completed` event, the turn it owes the
card's live home waits until the oldest such turn owed to that same home
(session and route) is 90 s old, or until 10 are waiting. They then go out as one
turn that names every card and carries each card's own text. A turn with a
single card reads the same as before. The reconcile tick flushes the turns, so a
lone turn still leaves after the window with no later arrival. Each delegation
keeps its own pending row and its own `boomerang_handback_delivered` receipt.
Pending rows survive a restart, and the next tick flushes them. Once the home
admits a coalesced turn, every card in it is recorded as owing only its receipt
(`turn_receipt_owed`) before any receipt is written. A restart or a failed board
write in between leaves that work for the next drain, which writes the missing
receipts and never sends the turn again. A completion that arrives while a turn
is being sent waits for the next batch. When the
coalesced turn is refused, each row records the attempt and retries alone under
the normal handback backoff. Every other handback goes out at once, as before:
surfaces, failures, blocked/review/human rows, `operator:` homes, and any row
that has already failed once. Turns for different sessions are never combined.
Off switch: create `<HERMES_HOME>/state/boomerang-coalesce.disabled` and every
completion gets its own immediate turn again.

#### Board-wake children

At most `delegation.boomerang.wake_child.max_concurrent` (default `10`) of these
children run at once in one gateway. Further wakes wait and start in arrival
order. A waiting wake is a persisted claim: a gateway restart puts it back in its
place without spending the wake's one restart retry, before any new wake gets a
slot, and its 45-minute limit starts when its child starts.

With `delegation.boomerang.wake_child.brief_facts: true` (default `false`, read at every
wake) the gateway makes a child's first reads itself, right before the child starts, and
puts them in its brief: the card with its last five comments and last run, and the PR the
event is about with its state, head, checks and changed files. The diff is included up to
`brief_diff_lines` changed lines (default `400`). Each part says when it was read. All reads
together get 10 seconds; one that fails or is late is left out with a line saying so. The
rules for that kind of event are quoted too, so the child need not load a skill for them.

On macOS a delegated child's shell commands start in the system's background tier,
which uses only the efficiency cores. With
`delegation.boomerang.wake_child.normal_priority: true` (default `false`) the commands
of a board-wake child start at normal priority instead. Every other delegated child,
including one that a board-wake child starts, stays in the background tier. The key is
read at every command, so a change needs no restart. While `config.yaml` cannot be read,
or the value is not a plain true, commands stay in the background tier. The child's
`tool terminal completed` log lines end in `tier=background` or `tier=normal`, the tier
the command started in; a command on another host (SSH) has no such suffix.

#### Copy of the chat, or a separate helper

The child (helper) that reads a card event for a chat is one of two kinds:

- **A copy of the chat** (a fork) runs on the chat's model and has the chat's conversation.
  This is the default while the chat is live in the gateway.
- **A separate helper** is a fresh child, normally on a model of its own. It gets a written
  brief. It has none of the chat's history, and no summary of it either.

Which one runs is a setting with three levels. The first level that is set decides:

| Level | Where | Value |
|---|---|---|
| 1. one card | the line `wake-model: <slot>` in the card's body | a slot name such as `opus`, or `inherit` |
| 2. one chat | `delegation.boomerang.wake_child.sessions.<home session id>` | a slot name, a model id, `provider/model`, or `inherit` |
| 3. every chat | `delegation.boomerang.wake_child.model` | the same as level 2 |

`inherit` means the chat's own model, so a copy. With no level set the result is the same. A
card line takes slot names only, because a worker can edit a card's body and must not be able
to pick a provider that the operator never chose.

One chat back to a copy:

```bash
hermes config set delegation.boomerang.wake_child.sessions.20261231_004328_33bff217 inherit
```

Every chat back to a copy, except where a card line or an entry for one chat says otherwise:

```bash
hermes config set delegation.boomerang.wake_child.model inherit
```

Neither command needs `--force`. `hermes config get delegation.boomerang.wake_child` prints every
key of this block with its current value. `hermes kanban show <card>` prints the home
session id as `session`. An entry belongs to that one session id, so a chat that gets a new id,
for example after `/new`, needs a new entry. Every level is read again for each event, with no
restart: the card line when the gateway takes the event, the two config keys when its helper
is about to start.

The brief of a separate helper holds:

- the event's own text, quoted as data and not as an instruction
- the type of the event and the actions allowed for that type
- a checklist for that type, when the type has one (a blocked card, a first review read, a
  job's report and some others do; a completed card does not)
- a sentence that says it is a fresh helper without the chat's conversation, and that it must
  read the card, its comments and the linked PR before it decides
- the format of its answer: one verdict block at the end, with the action, the evidence and a
  one-line summary
- with `delegation.boomerang.wake_child.brief_facts: true`, the card, its PR and the rules for
  that type, as described above; the helper is then told to read only what is still missing

A copy gets the same brief without the fresh-helper sentence. Everything else a separate helper
reads itself with its tools: the card, its comments, the PR with its checks and diff, files and
logs. Neither kind can change the board. A write is refused, except a comment, which is marked
as a subagent's. The helper returns a verdict, and the gateway checks it and carries it out.

With `delegation.boomerang.wake_child.lean: true` (default `false`) a separate helper starts small:

- its brief says what each allowed action means and which verdict the gateway accepts, so it loads no
  skill for that
- it has ten tools (`terminal`, `process_manage`, `read_file`, `write_file`, `patch`, `search_files`,
  `execute_code`, `skill_view`, `skill_search`, `lcm_status`), less any the chat leaves out, and no
  MCP tools. A `toolsets` cap on a [delegation route](delegation.md#delegation-strategies-delegationbackend)
  does not limit it: a helper runs on the chat's own route or on one set under `wake_child`, and
  neither carries a cap
- its skills index lists the skills such helpers load; it can still find and load every other one with
  `skill_search` and `skill_view`

The key is read each time a helper starts, so a change needs no restart and leaves running helpers
alone. A copy is the same with the key on or off, and so is a helper that runs on a pool host.

```bash
hermes config set delegation.boomerang.wake_child.lean true
```

A separate helper cannot know what is only in the chat: a decision, an exception or a
preference that was said there and written down nowhere else. Put decisions in a comment on
the card, where every helper reads them.

**More bookkeeping for one chat's helpers.** By default a helper settles few events itself and passes
the rest to the chat. This key lets the helpers of one chat's cards do more:

```bash
hermes config set delegation.boomerang.wake_child.wide_actions.20261231_004328_33bff217 true
```

| Event | The helper may also |
|---|---|
| a worker finished (`completed`) | drop a follow-up with a reason, leave a note |
| a report on a card (`mechanical_wake`) | close, park, resolve the finished job's obligation, drop a follow-up, leave a note |
| a park that ran out (`review_park_return`) | close, park again, drop a follow-up |

- **Off** is the default: no entry, or anything but `true`. The key is read at each event and again at
  each verdict, with no restart. `hermes config unset` on the same key turns it off. The id is that of the
  session the chat has now, also for a card made in an older session of it; after `/new` set the new one.
- **Close** asks the installation's card closer first (`scripts/kanban-review-merge-pass.py` in the Hermes root, as
  a dry run). When it says no, or is not installed, the event goes to the chat with the reason. A card
  with an open PR, a `merge-hold:` comment, `operator-read: required`, another open obligation or a
  card that waits for it (by a link, or parked on any board with `card_done:<its id>`) is never closed. Nor is one whose merged PR the board cannot tie to the card, by
  its branch for example.
- **Park** takes only a card in review, and needs the time it comes back. It may also end early on
  `pr_merged:<owner/repo#n>` or `card_done:<card id>`.
- No verdict starts a worker.
- **The chat** gets no turn for an event its helper finished. One line per event comes with the next
  message the chat gets for any reason, and the full text is a comment on the card. A line stays until the
  chat's transcript has it, for at most three messages.
- A report type on `kanban.wake_window.straight_to_chat` keeps its helper in such a chat.
- **Stop one action for every chat** with an empty file in `state/` of the Hermes root (in a profile's own
  `state/` it stops that profile's chats): `boomerang-wake-close.disabled`,
  `-park`, `-resolve-obligation`, `-drop-followup` or `-note` in the same form.

The trade, measured from 2026-12-30 to 2027-01-01 on one fleet (yours will differ):

| | Copy of the chat | Separate helper |
|---|---|---|
| Median run | 109 s | 479 s |
| Median model calls | 3 | 9 |
| Uses the chat model's allowance | yes | no, as long as it stays on its own model |

A copy is not always possible, also when the setting asks for one:

- **The chat is in the middle of a turn.** The copy is cut at the last request the chat
  completed. When there is nothing to cut yet, for example because the turn has only just
  started, the event waits up to 300 seconds. After that no helper runs, and the event itself
  goes to the chat with a line that says the session was busy.
- **The chat's prompt cache cannot be reused**, for example because the chat has been idle too
  long or its provider does not support copies. No helper runs, and the event itself goes to
  the chat.
- **The effort is overridden** (`wake-effort: <level>` on the card,
  `delegation.boomerang.wake_child.effort_sessions.<home session id>` or
  `delegation.boomerang.wake_child.effort`, in the same order). Another effort than the chat's
  own changes the request, so a fresh helper runs on the chat's model with that effort.
- **The chat is not live in the gateway**, for example right after a restart. A fresh helper
  runs on the chat's model, or on the `opus` slot when the chat is on a flagship model.

With `delegation.boomerang.wake_child.model` set, a child runs on that model instead
of the chat's own. It copies nothing of the chat, so it starts at once while the chat is in
the middle of a turn. A slot name (`opus`) runs on
`delegation.boomerang.wake_child.provider` when that is set, else on the chat's provider
when it lists the model, else on the provider `model.aliases` names for the slot
(an alias written without a provider names none).
A chat pinned to one seat keeps that seat for its own model: a child on another model runs
on the provider `model.aliases` names for it, else on the seat's pool.
Write a provider name in `wake_child.provider`, not `auto`. A one-seat provider whose seat is
reserved for Fable is passed over for any other model. If it fails, the event is run once more on the chat's model. Set
`delegation.boomerang.wake_child.fallback` to give these children their own chain:

```yaml
delegation:
  boomerang:
    wake_child:
      model: opus
      fallback: [claude-alr/opus, claude-dtlr/opus, cpa/sol]
```

Each entry is a slot name, a model id or `provider/model`. After the model's own route
fails, the entries are tried in order; an entry equal to the route that just failed is
passed over. An entry that cannot be used (unknown name, a provider that does not list
the model, provider routing filters configured) or that names a flagship model is
skipped with one warning in the log. A child that failed posts no "Subagent failed" notice in
the chat, because the event is run again or reported there. A `model` that cannot be used starts on the first
usable entry. When every entry has failed, the event runs on the chat's model, then on
the chat's own fallback list without its flagship entries, only if the chat's model is not a
flagship; for a flagship chat no further child runs, and the original wake
goes to the chat with a line naming the routes tried. A child that the provider's safety filter
refuses is not run on any other route: the wake goes to the chat with a line naming the route.
With a chain set, a route that is overloaded or down is left after one `agent.auto_recovery_cycles` cycle. `fallback: []` means no other
route, and still none on a flagship. An operator stop ends the child with no fallback.
The chain shares the wake's 45-minute limit.

`delegation.boomerang.wake_child.placement` names, per event type, where the child runs.
`studio` (every type unless said otherwise) is a thread of the gateway. `pool` starts one
short program per event whose model loop runs on a pool host, with the host's worker login:

```yaml
delegation:
  boomerang:
    wake_child:
      placement:
        main_train: pool     # results of a main-branch train; the only type that can say pool
      pool_profile: helper   # required for pool: the worker profile whose settings the host is sent, and the login of the child's model routes
```

Both settings are read from the gateway's own `config.yaml`, also for a chat of another profile.
Nothing else of the profile's `.env` is sent, so a pool child has no memory store, and a web
search backend that needs a key does not work in it. Its config has no MCP server and no credential
written out in it, except what its own model routes log in with. A route whose address or headers the
host cannot make from what is sent is left out, with a `route refused` line in
`kanban-helpers.log`. Its processes start with a fixed list of the host's environment variables.

A child of any other type would read text that people outside can write, so it is built to run in a box (`bwrap`, Linux
hosts only) without the host's logins and without a network. Its one way out is a socket to its model route, which has to
be a relay door on the pool host's own loopback. It has no web tools, no `gh` and no fallback route. It may use 4 GiB of
memory, its files included, and needs a systemd user manager on the host for that limit. Of the profile it is
sent the numbers and switches of the config, the model route and the model provider plugins. No child starts when one of
those files holds a known credential of the profile, or when one of the profile's credential files cannot be read whole (a line of `.env` that gives no value counts). No such
type can say `pool` yet.

Such a child has one more tool, `kanban_pull_request`. The computer that holds the board then reads GitHub with its own login
and sends back text only. The child names one of seven reads: `state`, `checks`, `diff`, `review_comments`, `issue_comments`,
`reviews` (with the head's commit statuses) or `file` (one text file of up to 1 MB as it is at the head commit, by its path and from a line on). It
cannot name a repository, a number, a commit or a card: the pull requests are the ones the event's card records as its own (its runs'
`pr_url` and `own_prs`, or the one its completion contract names), the newest four of them, in the fleet's repositories. There
is no write. An answer holds at most about 48,000 characters and says what was cut, one run has 20 reads, and a read that
takes too long is a refusal the child can report. What GitHub says reaches the model marked as untrusted data.

A pool child reads the card first, in code. Its only board tools are `kanban_show`,
`kanban_attachments` and `kanban_attachment_read` (and `kanban_pull_request` in a box), each for the event's own card only and without its parents' results or its assignee's other work, and its answer
is one record on the card (`boomerang_helper_answer`) that names the newest card event it saw.
A gateway that still runs code from before the grant gets no answer, and the reason says to restart it.
The gateway has a one-use grant minted for each event (`boomerang_helper_grant` on the card: a digest, the event and an
end time). The child shows it with every request, and the computer that holds the board refuses any
other card, any other command, and everything once the event has its answer.
The gateway applies the answer once, and only if nothing that matters has happened to the card
since: a status change, a send-back, a new PR head, or a comment by a person or a worker. An
answer that came too late goes to the chat as a reading, marked `card moved since` (or `PR head could not be read`). The child
may run on any ready pool host with either of the last two deployed versions that knows the grant, so a deploy that has
not reached every host yet does not hold it up; when no host is free within a minute, the reason says
how many hosts had which version. It is ended 10 minutes after it got its host, does not count against `max_concurrent`, and
survives a gateway restart. When there is no answer, the event goes to the chat as it is, under
`no helper answer: <reason>`. `<HERMES_HOME>/logs/kanban-helpers.log` has one line at each
start and end, with the host and the seconds per model call (a failed one counts too) and per tool call. The end line of a child
that was ended before it answered also says what it waited on then (`waited_on="tool terminal for 228.4 s"`); a `?`
in place of a count means its host did not say. To go back, set
the type to `studio`: children already running finish, and no new one starts on the pool.

#### When a waiting wake's turn comes

When a waiting wake's turn comes, the emergency stop
(`<HERMES_HOME>/state/boomerang-wake.disabled`), the card and its home session are
read again. With the stop present, or when a child may no longer handle the card
(for example it gained a `spend` tag), no child runs and the original wake goes to
the session that is the card's home now. A wake whose card was closed or deleted
meanwhile, or whose review was answered, ends with outcome `dropped` and leaves one
comment on the card that says why. A job's report (`mechanical_wake`) is not dropped
then: it goes to the home session. A comment, an edit or a new home does not void the
child's verdict; a new run, send-back or status change does.

Every child asks the emergency stop once more right before it starts, also a wake
that did not wait, a second child after an interrupt or a model fallback, and a
rerun after a restart. A child stopped there does not run, and the wake goes to the
card's home.

A delivery to a chat that does not answer within 300 seconds gives up the wake's
slot, stays owed and is retried.

#### Events that skip the helper

On a card at the `boomerang wake` level a background helper reads each event first. The
types in `kanban.wake_window.straight_to_chat` start no helper: the event goes to the
card's chat as one line, in the combined message when the window is on. The list is read
at every event, with no restart. Empty (the default) means every event keeps its helper.

The list is meant for events a helper seldom settles. In one measured week the helper
settled 0% to 21% of each of the nine types below, and the chat then made the decision
anyway, so the helper only added its run and its delay.

| Name | Event | Why it goes straight to the chat |
|---|---|---|
| `blocked_assess` | a worker blocked; it does not wait in the window | the worker asks for a ruling, which only the chat gives |
| `review-hold-landed` | a PR merged and its card is still open | the chat closes the card or says why it waits; the PR state is on the line |
| `review-hold-held` | a card was handed back and sits in the review hold | the hold ends with the chat's own ruling |
| `detached-run-ok` | a background job ended with exit code 0 | the chat started the job for a next step that it knows; exit code and last log line are on the line |
| `detached-run-failed` | a background job ended with any other exit code | as above: the chat decides whether to run it again or to fix it |
| `changes_requested` | a reviewer sent the work back | the worker starts again by itself; the chat only needs to know, and now and then rules on a finding |
| `prism-sendback` | the notice of a reviewer's send-back | as above |
| `closer-follow-ups` | follow-ups listed at close need a card or a drop | the chat decides, for each one, a card or a drop |
| `obligation-reconciler` | an open obligation is due | the obligation is the chat's own open decision |

Any other name is the event's `row` in the wake ledger, or for a `mechanical_wake` the
`source` its producer gave.

```yaml
kanban:
  wake_window:
    straight_to_chat: [blocked_assess, detached-run-ok, detached-run-failed]
```

A line has the card's status and assignee, each PR with its state and head, for a job the
exit code and the last log line, and then the event's own words. It is at most 400
characters and ends with `more on the card` when it was cut. An event whose card is done
or archived by the time it would leave is dropped, and so is one the chat has already
acted on since the event (it closed the card, sent it back or approved it). That also
holds for a combined message that waits behind the chat's running turn: a card's line
leaves it when all its events are overtaken. The reason is in the wake ledger.

#### Send-backs whose worker is already running again

With `kanban.wake_window.sendback_line_only: true`, the line of a send-back
(`changes_requested`, `prism-sendback`) starts no turn while the card's worker is on it
again. The line waits in the window and leaves with the next card message the chat gets for
any other reason; a person's message or a background job's result does not take it along.
It fills the room the other cards leave under `max_cards`, so with `max_cards: 1` it leaves
only with another wake of its own card. It needs the window (`min_wait` above `0`) and the
event's type on `straight_to_chat`; otherwise, and with the key off (the default), nothing
changes. The key is read at every event and while a line waits, with no restart.

"On it again" is read from the board: a worker claimed the card after the send-back, and
that run is open, or it ended by handing the work back (`review_requested` or `completed`).
A run that began before the send-back, or a reviewer's run, does not count. The board is
asked when the event arrives, every 10 seconds while the line waits, and right before a
message leaves, so a worker that starts within `min_wait` counts too. A chat that gets the
event at once under `quiet_first` gets it before its worker has started, and so as a turn.

When the run ends any other way (crash, timeout, block, reclaim), the line is an ordinary
wake again: its wait counts from the event, so it normally leaves within 10 seconds of the
board recording the end. The same happens when the board cannot be read, and after a gateway
restart the board is asked again. The `reason` in the wake ledger says which run was read and
that the line starts no turn, or why it may start one again.

#### The wake ledger

Each wake that ends adds one line of JSON to
`<HERMES_HOME>/gateway/kanban_boomerang_wake.terminal.jsonl`, once its delivery to the
chat is done. A later line with the same `key` replaces the earlier one. Rows are kept
for seven days. Times are Unix seconds. A field is null when that stage did not happen:

| Field | Meaning |
|---|---|
| `row` | the kind of read the event asked for |
| `outcome` | what happened, for example `surfaced`, `complete`, `dropped`, `merged`, `straight_to_chat` |
| `reason` | why, never empty; `no reason recorded` is a bug and is also logged as a warning |
| `event_ts` | when the board event was written |
| `claimed_at` | when the gateway took the event |
| `queued_at` | its place in line; a wake that took over an older one has the older one's place; null for a blocked card whose one assessment is spent, which goes straight to the owner, and for a `pool` child, which never waits in line |
| `slot_at` | when its turn came; null if it never came, with `max_concurrent: 0`, or for a `pool` child |
| `child_started_at` | when the first child that ran left the delegate queue and started; null when `child_ran` is `true` but its start is not known |
| `finished_at` | when the claim closed |
| `child_ran` | `true` when a child ran, else `false` |
| `child_mode` | `fork` or `fresh`, for the last child that ran |
| `child_route` | the `provider/model` that child ended on |
| `fallback` | every route tried, in order, when there was more than one; also one whose child never started, and one tried again after another |

To count tokens, join `delegation_id` to the turn ledger. Rows written before these
fields existed do not have them.

The waiting wakes are in `<HERMES_HOME>/gateway/kanban_boomerang_wake.json`. When that
file is damaged, the gateway keeps it beside the original as
`kanban_boomerang_wake.damaged-<date>.json`, logs an error, pages once and goes on
with an empty queue. The wakes in the kept file are not run.

A waiting wake is merged into a newer wake for the same card and the same live
home session when both ask for the same kind of read, or when the card has changed status
since the older one arrived. The newer wake takes the older one's place in line
and carries its text; the older claim closes with outcome `merged` and names the
newer one in `merged_into`. Wakes a job reports (`mechanical_wake`) are never
merged, and a wake whose child has started is never merged.

`hermes gateway status` shows how many children run, how many wakes wait and how
long the oldest has waited. The gateway log has one `queued` line per wake that
waits and one `starts after N s in the queue` line when it starts.

Off switch: `max_concurrent: 0` starts every wake at once. The setting is read at
every wake, with no restart. Questions between sessions
(`delegation.boomerang.ask_session`) do not count towards the cap.

| Key | Default | Description |
| --- | --- | --- |
| `wake_defer_ceiling_s` | `1200` | A wake the contention gate (`wake_load_gate`) downgrades is DEFERRED, never dropped, whatever its kind and whoever owns the card: the passive line posts as usual and a pending-wake row (`<HERMES_HOME>/gateway/kanban_pending_wakes.json`, survives restart) is re-evaluated every notifier poll. The wake fires with its original handoff text plus `(deferred Nm under <reason>)` when the gate clears or after this many seconds, whichever comes first; a row whose owner acted on the card meanwhile, or whose card went done/archived, is dropped with a `kanban wake deferred dropped` log line. A wake the card's owner already got from the owner side meanwhile is not sent again. With `records.owed_wakes: "on"`, a wake deferred under a `HERMES_KANBAN_DB` pin waits for that file; when the file is not back after 24 hours, the chat gets one line that names the card and both files, and the wake is kept. Each event gets a `deferred` row with the reason in `<HERMES_HOME>/logs/kanban-wake-releases/`, and one for how it ended. For a human-owned card (a `human:*` assignee or reviewer) the HOST half of the gate is the dispatcher LoadGate's `proc_paused` state, not load1 alone; the lane-headroom probe still applies. |
| `wake_window` | `{min_wait: 0, per_event: 0, max_wait: 0, quiet_first: 0, max_cards: 12, straight_to_chat: [], sendback_line_only: false}` | How long the card wakes for one chat wait, so that they leave as one combined message. Seconds, read at every release: `hermes config set kanban.wake_window.min_wait 120` needs no restart. `kanban.wake_window.min_wait`: the message leaves this long after the first waiting wake; `0` turns the window off. `kanban.wake_window.per_event`: and not before this long after the latest wake that joined. `kanban.wake_window.max_wait`: but never later than this after the first one; `0` means no later than `min_wait`. `kanban.wake_window.quiet_first`: a chat that got no card message for this long gets the next wake at once; `0` is off. `kanban.wake_window.max_cards`: most cards in one message, the rest follow right behind it. A blocked worker's wake never waits and takes everything that waits for its chat along. Each card has one line with all its wake says (handoff, review reason, red PR), the newest event first and its older ones after `also:`. Waiting wakes are kept in `kanban_pending_wakes.json` and survive a restart. Each release writes one `kanban_wake_window release` log line with the chat, the events, the cards, the oldest wait, the rule (`min`, `per_event`, `max`, `quiet_first`, `blocked`, or `retry` after the chat refused it) and the numbers it used. While `min_wait` is above `0`, the older hold of ten minutes per card is off. `kanban.wake_window.straight_to_chat`: the card events that start no helper, see [Events that skip the helper](#events-that-skip-the-helper). `kanban.wake_window.sendback_line_only`: a send-back whose worker is already running again starts no turn, see [Send-backs whose worker is already running again](#send-backs-whose-worker-is-already-running-again). |
| `wake_queue` | `{fold_after: 0}` | `kanban.wake_queue.fold_after`: how old, in seconds, the oldest card wake waiting in a busy chat's queue may get. `0`, the default, turns the fold off. Read at every turn end, no restart: `hermes config set kanban.wake_queue.fold_after 1800` turns it on, `0` turns it off again. The queue gives one item per turn. At the first turn end past this age with no person's message waiting, all waiting wakes are folded into one `[wake digest]` per destination. It takes the place of its first wake, so it runs next, after anything older that cannot fold (a wake alone for its destination, a plugin message), and ahead of a goal continuation, which keeps its own turn. Once a digest had its turn ahead of a continuation, the continuation runs next, before any new fold. Each card has one line with all its wake says (a wake that already sat in a digest keeps the line it has there); a card that closed while its wake waited has no line, unless its wake is news for a closed card or the line holds a helper's read, and a digest with nothing left takes no turn. A turn that is running is never cut short. A turn that ends with a job result or steer it has not read yet does not fold; the next turn end does. Each fold writes one `queue_mgmt op=fold_wakes` log line. |
| `kanban.boomerang_wake_rows.timer_end` | `true` | When a parked card's timer ends and the card returns to review, a helper starts for it beside the chat's own wake for that timer. `false`: no helper starts, and the chat's own wake, which says why the card was parked, is the only message. If that wake would not go to the subscribed chat (`wake_owner_session` off, `wake: off` on the card, another home), the return to review wakes the chat itself. A card that a person unparks keeps its helper. Read at every event, no restart. |
| `notify_suppress` | `{enabled: true, kinds: [completed, archived], self_window_min: 30, closers: [...]}` | Redundant-notification filter on both the subscription notifier and the owner wake. An event whose kind is in `kinds` is withheld from the chat (no line, no wake) when the receiving side caused it itself: the event's `actor_session_id` is the card's home / subscriber session, its `actor_profile` is the home session's operator profile (`default`/`apollo` are one operator), or it was written by one of `closers` (the review-card merge pass) within `self_window_min` minutes after that operator's own `review_coverage` APPROVE on the card. A `notify_suppressed` task event (`event_id`, `kind`, `reason`, `actor`, `path`) records every withheld event, and with `lifecycle_channel` set the line still posts there tagged `[suppressed:<reason>]`. `review_requested`, `changes_requested`, `blocked`, `block_loop_detected`, `crashed`, `timed_out`, `gave_up`, `stalled`, `skipped_nonspawnable` and the last-blocker-done owner wake are never suppressed, whatever `kinds` says; an event with no resolvable actor or operator is delivered (fails open to noise). Subscriptions whose only delivery is the wake (`delivery_mode: wake`, `api_server`) are exempt. `actionable_only` (default `true`) also withholds the WAKE, never the line, when it carries no decision for the owner: a red handback whose every red is inherited from main, a red already woken at the same (card, PR, head, red-set), a handback whose card left `review` before the wake ran, the home session's own `changes_requested`/`review_requested`/`blocked`/`archived` echoed to the home chat, and a `changes_requested` a closer stamped (`actor_profile` exactly one of `closers`). Every withheld event is listed by `kanban show` under "Withheld notifications" (`withheld_notifications` in `--json`). `enabled: false` is the kill switch. |

**Cards with no home (orphans).** `hermes kanban create` (and the `kanban_create` tool) refuses a card that resolves no home session (no session identity, no homed `--parent`, no homed worker lineage) when the caller is a dispatched worker, a cron script, or the gateway's in-process `/kanban`. Pass `--session <sid>`, `--home operator`, or `--unhomed` to mint it unhomed on purpose. A create typed by hand at a terminal is allowed and prints a warning. A gateway reply that is a bare number (`2`) to an orphan-card menu line re-homes that option's card. Re-homes are final.

And the two auxiliary LLM slots:

| Key | Purpose |
|---|---|
| `auxiliary.kanban_decomposer` | Model that produces the task graph (called by Decompose). Set `provider`/`model` to override the main chat model. |
| `auxiliary.profile_describer` | Model that auto-generates agent descriptions (called by `hermes profile describe --auto`). |

### Architecture

The GUI is strictly a **read-through-the-DB + write-through-kanban_db** layer with no domain logic of its own:

<!-- ascii-guard-ignore -->
```
┌────────────────────────┐      WebSocket (tails task_events)
│   React SPA (plugin)   │ ◀──────────────────────────────────┐
│   HTML5 drag-and-drop  │                                    │
└──────────┬─────────────┘                                    │
           │ REST over fetchJSON                              │
           ▼                                                  │
┌────────────────────────┐     writes call kanban_db.*        │
│  FastAPI router        │     directly — same code path      │
│  plugins/kanban/       │     the CLI /kanban verbs use      │
│  dashboard/plugin_api.py                                    │
└──────────┬─────────────┘                                    │
           │                                                  │
           ▼                                                  │
┌────────────────────────┐                                    │
│  ~/.hermes/kanban.db   │ ───── append task_events ──────────┘
│  (WAL, shared)         │
└────────────────────────┘
```
<!-- ascii-guard-ignore-end -->

### REST surface

All routes are mounted under `/api/plugins/kanban/` and protected by the dashboard's ephemeral session token:

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/board?tenant=<name>&include_archived=…` | Full board grouped by status column, plus tenants + assignees for filter dropdowns |
| `GET` | `/tasks/:id` | Task + comments + events + links |
| `POST` | `/tasks` | Create (wraps `kanban_db.create_task`, accepts `triage: bool` and `parents: [id, …]`) |
| `PATCH` | `/tasks/:id` | Status / assignee / priority / title / body / result |
| `POST` | `/tasks/bulk` | Apply the same patch (status / archive / assignee / priority) to every id in `ids`. Per-id failures reported without aborting siblings |
| `POST` | `/tasks/:id/comments` | Append a comment |
| `POST` | `/tasks/:id/specify` | Run the triage specifier — auxiliary LLM fleshes out the task body and promotes it from `triage` to `todo`. Returns `{ok, task_id, reason, new_title}`; `ok=false` with a human-readable reason on "not in triage" / no aux client / LLM error is a 200, not a 4xx |
| `POST` | `/tasks/:id/decompose` | Run the kanban decomposer — auxiliary LLM produces a task graph and the helper atomically creates the children + links the root + flips `triage → todo`. Returns `{ok, task_id, reason, fanout, child_ids, new_title}`. Same 200-on-LLM-error convention as `/specify`. |
| `GET` | `/profiles` | List installed agents with their descriptions (consumed by the dashboard's agent-description editor and the orchestrator picker). |
| `PATCH` | `/profiles/:name` | Set or clear an agent's description (user-authored — `description_auto: false`). Returns `{ok, profile, description}`. |
| `POST` | `/profiles/:name/describe-auto` | Generate a description for an agent via `auxiliary.profile_describer`. Persists with `description_auto: true` so the dashboard can surface a "review" badge. |
| `GET` | `/orchestration` | Read the kanban orchestration settings (`orchestrator_profile`, `default_assignee`, `auto_decompose`) plus the *resolved* effective values after fallbacks. |
| `PUT` | `/orchestration` | Update one or more of the three orchestration keys in `config.yaml`. Validates that non-empty agent names actually exist. |
| `POST` | `/links` | Add a dependency (`parent_id` → `child_id`) |
| `DELETE` | `/links?parent_id=…&child_id=…` | Remove a dependency |
| `POST` | `/dispatch?max=…&dry_run=…` | Nudge the dispatcher — skip the 60 s wait. Honours `kanban.max_in_progress` and `kanban.max_in_progress_per_profile`; `max` replaces `kanban.max_spawn` only |
| `GET` | `/config` | Read `dashboard.kanban` preferences from `config.yaml` — `default_tenant`, `lane_by_profile`, `include_archived_by_default`, `render_markdown`, and whether `needs_you` is on |
| `GET` | `/needs-you` | Open saved questions and the owner's cards across every board and agent, newest first, plus `unread` (sources that could not be read) and `left_out` (how many questions were left out, and why). 404 while `dashboard.kanban.needs_you` is off |
| `WS` | `/events?since=<event_id>` | Live stream of `task_events` rows. Without `since` the stream starts at the board's current tail (the `/board` snapshot already holds the past); pass `since=<latest_event_id>` to catch up from there, or `since=0` to replay history |

Every handler is a thin wrapper — the plugin is ~700 lines of Python (router + WebSocket tail + bulk batcher + config reader) and adds no new business logic. A tiny `_conn()` helper opens `kanban.db` through `connect()`, which initializes it on the first read or write in each process and skips the schema pass and integrity probe after that, so a fresh install works whether the user opened the dashboard first, hit the REST API directly, or ran `hermes kanban init`.

### Dashboard config

Any of these keys under `dashboard.kanban` in `~/.hermes/config.yaml` changes the tab's defaults — the plugin reads them at load time via `GET /config`:

```yaml
dashboard:
  kanban:
    default_tenant: acme              # preselects the tenant filter
    lane_by_profile: true             # default for the "lanes by profile" toggle
    include_archived_by_default: false
    render_markdown: true             # set false for plain <pre> rendering
    needs_you: ""                     # your card lane, e.g. human:alex, turns the "Needs you" list on
```

Each key is optional and falls back to the shown default.

### The "Needs you" list

`dashboard.kanban.needs_you` is off by default. Set it to the lane your own cards are assigned to (`human` or `human:<name>`) in the main `config.yaml`, and the Kanban tab gets a **Needs you** button (`/kanban?view=needs-you` opens it directly). The list is read-only and shows, newest first:

- every open question an agent put to you with `clarify(wait=false)`, from every agent, with its options, what waits on it, its picture or page, and a link to the chat;
- every card in your lane that is ready for you: not done, not scheduled for later, and not waiting on another card.

You answer in the linked chat. A question that spends money or cannot be undone says so.

A question is listed only when it was put to you on that platform, so set your user ID for each platform you are asked on, in the main `config.yaml`. The page says how many questions it left out and why: they were put to somebody else, they came from a turn no person started, that platform has no ID set, or their chat could not be told. Without any ID, only cards are listed.

```yaml
discord:
  ask_owner_id: "123456789012345678"   # also decides whose button tap counts
telegram:
  ask_owner_id: "987654321"            # the same on Telegram; on any other platform it is used by this list only
```

While the list is on, agents are told to say what waits on each question, and to close a question they settled another way. Running conversations can still ask, and pick up the changed `clarify` tool in their next session. Set the key back to `""` to turn all of it off.

### Security model

The dashboard's HTTP auth middleware [explicitly skips `/api/plugins/`](./extending-the-dashboard#backend-api-routes) — plugin routes are unauthenticated by design because the dashboard binds to localhost by default. That means the kanban REST surface is reachable from any process on the host.

The WebSocket takes one additional step: it requires the dashboard's ephemeral session token as a `?token=…` query parameter (browsers can't set `Authorization` on an upgrade request), matching the pattern used by the in-browser PTY bridge.

If you run `hermes dashboard --host 0.0.0.0`, every plugin route — kanban included — becomes reachable from the network. **Don't do that on a shared host.** The board contains task bodies, comments, and workspace paths; an attacker reaching these routes gets read access to your entire collaboration surface and can also create / reassign / archive tasks.

Tasks in `~/.hermes/kanban.db` are agent-agnostic on purpose (that's the coordination primitive). If you open the dashboard with `hermes -p <profile> dashboard`, the board still shows tasks created by any other agent on the host. Same user owns all agents, but this is worth knowing if multiple personas coexist.

### Live updates

`task_events` is an append-only SQLite table with a monotonic `id`. The WebSocket endpoint holds each client's last-seen event id and pushes new rows as they land. When a burst of events arrives, the frontend reloads the (very cheap) board endpoint — simpler and more correct than trying to patch local state from every event kind. WAL mode means the read loop never blocks the dispatcher's `BEGIN IMMEDIATE` claim transactions.

### Extending it

The plugin uses the standard Hermes dashboard plugin contract — see [Extending the Dashboard](./extending-the-dashboard) for the full manifest reference, shell slots, page-scoped slots, and the Plugin SDK. Extra columns, tenant-filtered layouts, or full `tab.override` replacements are all expressible without forking this plugin. The dashboard has no per-card slot; on the desktop board, plugins add per-card labels through the `KANBAN_CARD_AREAS.badges` contribution area (see [Desktop Plugin SDK](../../developer-guide/desktop-plugin-sdk.md#kanban-card-badges)).

To disable without removing: add `dashboard.plugins.kanban.enabled: false` to `config.yaml` (or delete `plugins/kanban/dashboard/manifest.json`).

### Scope boundary

The GUI is deliberately thin. Everything the plugin does is reachable from the CLI; the plugin just makes it comfortable for humans. Auto-assignment, budgets, governance gates, and org-chart views remain user-space — a router agent, another plugin, or a reuse of `approval/gate.py` — exactly as listed in the out-of-scope section of the design spec.

## Studio placement pins

A first-line `host: studio` or `host: mac-studio*` needs a `requires:` line
naming a Studio-served capability. By default, create and body edits accept an
unjustified pin unchanged, print a warning listing accepted words, and persist
one placement notice shared with dispatch. The words come from
`fleet/host-capabilities.json` (the Studio row plus `control-plane-read`). Add `requires: studio-state` only when the task
needs that state; otherwise remove the pin. Work on the Studio machine itself (its
disk, containers, services, files) runs from a pool host: write `requires: none` and
`reach: studio`, and the worker runs each Studio command with `ssh -n studio '<command>'`.
`requires: studio-host` pins the card to the Studio. Create, `edit --body`/`--body-file`
and the dashboard refuse it. On a card a worker runs, the CLI override is
`--studio-pin-ok "ssh cannot: <why>"`, for work ssh cannot do, such as data that must
not leave the Studio; any other reason is refused. Giving a pinned card from a human
to a worker needs that reason too, recorded with `edit --body-file <file> --studio-pin-ok`. When `CARD_NEEDS` already identifies
Studio relay, launchd, Obsidian vault, skills tree or live Studio tree work, the
entry path adds `requires: studio-state` and create reports the derivation.
`kanban.studio_pin_requires_reason` accepts `notice` (default), `refuse` (opt-in
rejection), or `off` (no entry warning, notice, or derivation). Legacy booleans
remain supported: `true` means `refuse`, `false` means `off`. Refusal is not armed
by default. An absent or invalid capability map retains the existing safe-local behavior.

To keep a card off a host, write a line `not-on: <host>[, <host>]` in its body (a pool host,
one of its registered aliases, or `studio`), for example `not-on: mbp-2026` for work that must
not go to a laptop. It holds for every start, retry and review run, and for
`hermes kanban admit`. The line is about where the card is placed, that is its workspace and its
commands. A card that no other host can take waits with the reason `not_on_left_out`. One that
could start on that host only (a `host:` pin, files kept there) waits with `not_on_host`; a
worktree card whose clone there is clean and pushed moves to another host instead. A word that
names no host holds the card too, so a typo never places it. `hermes kanban allocation <id>`
shows the line.

Card prose alone never pins a card to the Studio
(`kanban.placement.prose_pins_advisory`, root config, read per tick, default
`true`). A `CARD_NEEDS` match, a body-sniffed capability or a skill named in the
body is recorded as the `placement` event's `advisory` list plus one card comment
starting `placement advisory:`, and the card starts on a pool host. A pool host that
has what a `CARD_NEEDS` word names is tried first, and any other host the card can use
takes it when that one cannot. If the work
really needs the Studio, the worker blocks with `kind=capability` and the
dispatcher re-routes it once to `host: studio` with a `requires:` word. A
`requires:` line, an attached skill, a `host:` pin or a structural fact still
holds a card. `false` restores the old prose holds.

Legacy bare pins can still reach dispatch. The dispatcher logs their removal at
WARNING (rate-limited per card) and persists one card comment beginning
`[placement] bare host: studio dropped: add requires:`. Repeated ticks and
restarts do not duplicate that comment. Placement policy and admission bands
are unchanged.

## CLI command reference

This is the surface **you** (or scripts, cron, the dashboard) use to drive the board. Workers running inside the dispatcher use the `kanban_*` [tool surface](#how-workers-interact-with-the-board) for the same operations — the CLI here and the tools there both route through `kanban_db`, so the two surfaces agree by construction.

```
hermes kanban init                                     # create kanban.db + print daemon hint
hermes kanban create "<title>" [--body ...] [--assignee <profile>]
                                [--parent <id>]... [--tenant <name>]
                                [--workspace scratch|worktree|worktree:<path>|dir:<path>]
                                [--branch <name>]
                                [--priority N] [--triage] [--idempotency-key KEY]
                                [--max-runtime 30m|2h|1d|<seconds>]
                                [--max-retries N]
                                [--goal] [--goal-max-turns N]
                                [--skill <name>]...
                                [--started-by CLASS[:MESSAGE_ID]] [--owner-notices "<one line>"]
                                [--json]
hermes kanban list [--mine] [--assignee P] [--status S] [--tenant T] [--archived]
        [--workflow-template-id <id>] [--current-step-key <key>]
        [--sort completed-desc|created|created-desc|priority|priority-desc|status|assignee|title|updated]
        [--json]
hermes kanban show <id> [--json]
hermes kanban assign <id> <profile>                    # or 'none' to unassign
hermes kanban reassign <id>... <profile>               # bulk re-assign tasks to a profile
hermes kanban edit <id> [--title ...] [--body ...]     # edit task title / body / priority in place
        [--priority N]
hermes kanban promote <id>...                          # move todo/blocked tasks to ready (recovery)
hermes kanban schedule <id> [reason] [--at <ISO8601> | --now]  # park in Scheduled; --at (alias --until) sets the timed wake
hermes kanban diagnostics [--json]                     # board health snapshot (alias: diag)
hermes kanban diagnostics --placement [--json]         # read-only pool view: band, streak, projected() per host + the rung take() would pick
hermes kanban link <parent_id> <child_id>
hermes kanban unlink <parent_id> <child_id>
hermes kanban claim <id> [--ttl SECONDS]
hermes kanban comment <id> "<text>" [--author NAME]

# Bulk verbs — accept multiple ids:
hermes kanban complete <id>... [--result "..."] [--force] [--dry-run]
                                    # --dry-run: print every refusal the close would meet, or OK; writes nothing
hermes kanban block <id> "<reason>" [--ids <id>...] [--kind KIND] [--until <ISO|+6h>]
                                    # --kind deferred --until T: park until T, wake to ready, no page
hermes kanban unblock <id>... [--start-beside RUN]
                                    # RUN: let the next run start although RUN is not proven dead
hermes kanban archive <id>... [--reparent CARD | --release-children]
                                    # refused while an open card waits on <id>: move it to CARD, or let it go

hermes kanban request-review <id> [--summary "..."] [--metadata JSON] [--reviewer PROFILE]
hermes kanban request-changes <id> "<required changes>"               # active reviewer -> implementer
hermes kanban reopen-review  <id>... [--reason "..."]                 # changes requested: 'review' -> ready/todo

hermes kanban tail <id>                                # follow a single task's event stream
hermes kanban watch [--assignee P] [--tenant T]        # live stream ALL events to the terminal
        [--kinds completed,blocked,…] [--interval SECS]
hermes kanban heartbeat <id> [--note "..."]            # worker liveness signal for long ops
hermes kanban runs <id> [--json]                       # attempt history (one row per run)
hermes kanban assignees [--json]                       # profiles on disk + per-assignee task counts
hermes kanban dispatch [--dry-run] [--max N]           # one-shot pass
        [--failure-limit N] [--json]
hermes kanban daemon --force                           # DEPRECATED — standalone dispatcher (use `hermes gateway start` instead)
        [--failure-limit N] [--pidfile PATH] [-v]
hermes kanban stats [--json]                           # per-status + per-assignee counts
hermes kanban session-closeout <sid>... [--out PATH] [--vault-out PATH] [--vault DIR]
        [--root DIR] [--no-network] [--check] [--json]  # read-only closeout of a session's cards on every board:
                                                        # status accounting, waves/rounds, rulings, open remainder,
                                                        # blackbox cost, root-cause ledger, ang-closeout gates
hermes kanban log <id> [--tail BYTES]                  # worker log from ~/.hermes/kanban/logs/
hermes kanban notify-subscribe <id>                    # gateway bridge hook (used by /kanban in the gateway)
        --platform <name> --chat-id <id> [--thread-id <id>] [--user-id <id>]
        [--chat-type dm|group|channel|thread] [--delivery-mode notify|notify+wake|wake]
hermes kanban notify-list [<id>] [--json]
hermes kanban notify-unsubscribe <id>
        --platform <name> --chat-id <id> [--thread-id <id>]
hermes kanban context <id>                             # what a worker sees
hermes kanban specify [<id> | --all] [--tenant T]      # flesh out a triage-column idea
        [--author NAME] [--json]                       #   into a full spec and promote to todo
hermes kanban gc [--event-retention-days N]            # workspaces + old events + old logs
        [--log-retention-days N]                       #   (negative N is rejected; 0 disables that sweep)
```

All commands are also available as a slash command in the interactive CLI and in the messaging gateway (see [`/kanban` slash command](#kanban-slash-command) below).

`--max-retries` is a per-task circuit-breaker override for the dispatcher. `--max-retries 1` blocks the task on the first non-successful attempt, while `--max-retries 3` allows two retries and blocks on the third failure. Omit it to use `kanban.failure_limit` from `config.yaml`, then the built-in default.

### Concurrency, scheduling, and child promotion config

| Config key | Default | What it does |
|------------|---------|--------------|
| `kanban.max_in_progress` | unset (memory-derived) | Caps the number of simultaneously running tasks. When the board already has N running, the dispatcher skips spawning more — useful for slow workers (local LLMs, resource-constrained hosts) so they finish what they have before more pile up and time out. Unset derives a default from system memory (`MemTotal / 512 MiB`, clamped 2–8; no cap where memory is unreadable). Invalid or below-1 values log a warning and behave as unset. Live: an edit applies on the next dispatcher tick, no gateway restart. |
| `kanban.max_in_progress_per_profile` | unset (unlimited) | Per-agent variant of `max_in_progress` — caps how many tasks any single assignee agent may run concurrently. Useful when one agent is slow or rate-limited but others should keep flowing. Applies alongside the board-wide `max_in_progress`; both must allow a spawn for it to proceed. Live like `max_in_progress`. |
| `kanban.dispatch_profiles` | unset (any existing agent) | Per-home claim allowlist for boards shared across Hermes homes. When the key is present, this home's dispatcher only claims cards whose assignee is listed — fail-closed: an empty list, `null` or a bare `dispatch_profiles:` claims nothing, and a config read that fails logs a warning and claims nothing; other assignees land in `skipped_nonspawnable`. Only omitting the key means "any existing agent". `hermes kanban diagnostics` prints the resolved value for this home (`any`, the listed names, or `none (fail-closed: …)`). See [Shared boards across homes](#shared-boards-across-homes). |
| `kanban.auto_promote_children` | `true` | After `decompose_triage_task()` produces children with no parent-blocker dependencies, they're automatically promoted to `ready` so the dispatcher can pick them up. Set to `false` to require manual review — children stay in `todo` until you promote them. |
| `kanban.default_workdir` | unset | Board-level default working directory applied to new tasks when neither `--workspace` nor the task itself overrides it. Per-task `workspace:` still wins. |

```yaml
kanban:
  max_in_progress: 2
  auto_promote_children: false
  default_workdir: ~/work/active-project
```

The concurrency caps — `kanban.max_in_progress`, `kanban.max_in_progress_per_profile` and
`kanban.max_spawn` — are re-read on every dispatcher tick, so an edit takes effect within one
`kanban.dispatch_interval_seconds` **without restarting the gateway** (a restart interrupts every
in-flight worker). A changed cap logs one line naming the old and new value. Lowering a cap never
stops a running worker: the dispatcher stops spawning until the running count is back under it.
A read the dispatcher cannot trust keeps the current caps and logs one warning: a `config.yaml`
that is empty or unreadable (as when an editor is mid-save), a `kanban` section that is not a
mapping, or a cap that is not a whole number. So a `max_spawn: 0` pause holds through a save.
The interval, failure limit, stale timeout, orphan reconcile and default assignee settings are
read once at gateway start.

### Provider quota recovery

Workers publish atomic, per-run exit receipts under
`<board-db-directory>/runs/<task_id>.<run_id>.exit.json`. The dispatcher reads
the exact run's receipt before consulting process status, so another gateway
subprocess reaper cannot turn a quota exit into a crash. Ordinary and goal-mode
workers use the same result-aware exit path. Rate-limit, billing, exhausted
subscription-pool, and upstream provider capacity failures (529 / 503 /
"servers are currently overloaded") exit with code 75; app-level 500s,
assertions, OOMs, and tool failures remain errors. The receipt carries an
`exit_class` (`quota`, `pool_exhausted`, `upstream_capacity`) so telemetry can
tell a quota wall from a capped relay pool from a full vendor, while all three
share the same retry-preserving handling. A quota exit returns to the run's
source lane (`ready` or `review`) without increasing `consecutive_failures`.

```yaml
kanban:
  rate_limit_cooldown_seconds: 300  # nonnegative integer; 0 retries next tick
  provider_health_probes: {}       # opt-in provider name -> HTTP(S) health URL
```

Configure probes on the dispatcher's profile, for example
`provider_health_probes: {my-pool: "http://localhost:8080/health"}`. The effective
provider follows the worker's explicit task override, inline `provider/model`
override, then the assigned profile's model provider. Before claiming a task in
either lane, the dispatcher probes its configured URL with a one-second timeout
(at most once per URL per tick). `eligible_count: 0` or `status: all_capped`
leaves the card in its lane and emits `deferred` with `reason: provider_capped`
and the probe's `reset_at`, if supplied. The next tick checks again. Missing,
malformed, or unreachable probes do not prevent dispatch.

Claude Duet promo credit lapses every week. With the switch on, the dispatcher starts
new worker cards on the Duet model of the same slot (`opus-t`, `fable-t`, `sonnet-t`)
while the duet lane reports enough credit about to lapse:

```yaml
kanban:
  duet_credit:
    enabled: false        # true turns it on; read on every start, no restart
    min_lapse_usd: 100    # act while at least this much lapses within 24 h
```

One card at a time runs on Duet for each $100 of lapsing credit (at least one), and never
more than half the usable seats. Only a card's first run moves. A card stays on its own model when it
names a model or provider, has an image attached, says `no-duet` in its body, or is
assigned to a foreign-lane profile. The move is recorded as a `dispatch_provider_fallback`
event with `reason: duet_credit`. The rule stops by itself when the lane refuses work or
the promotion has ended.

To repair older quota failures that were counted as crashes:

```bash
hermes kanban repair --reclassify-quota-crashes --board my-board --dry-run --json
hermes kanban repair --reclassify-quota-crashes --board my-board --json
```

Dry-run opens the board read-only without schema migrations. Review its proposed
run IDs before applying: historical classification uses the crash event's saved
stderr quota patterns. Apply changes only still-crashed run outcomes, preserves
the original events, and appends audit events. It discounts matching failures
only in the current automatic crash-breaker streak, releasing cards below their
recorded limit while preserving dependency and review-lane gating. Explicit human
blocks, live claims, successful cards, and unrelated crashes are not reopened.
Repeating the repair does not discount the same run twice.

### Scheduled parks wake on their deadline

`hermes kanban schedule <id>` (or a worker's `kanban_schedule` tool call) parks a card in
**Scheduled**: it is never dispatched while it waits. Give the park a wake time and the dispatcher
returns it to `ready` (or `todo` while a parent is still open) on the first tick at or after that time.
One wake time means one wake:

```bash
hermes kanban schedule t_1234 "vendor reopens Monday" --at 2026-10-19T09:00:00+02:00
hermes kanban schedule t_1234 --now                      # wake on the next tick
hermes kanban create "nightly backup audit" --assignee ops --until 2026-10-19T03:00:00Z
hermes kanban block t_1234 "retry after the freeze" --kind deferred --until +6h
```

`--until` is an alias of `--at`; both also work on a card that is already scheduled. A worker parks its
own card with the `until` field of `kanban_schedule` (or `SCHEDULED_UNTIL=<ISO8601>` in its `reason`),
or with `kanban_block`, `kind=deferred` and `until`. A wake time that cannot be read is refused rather than parked, and so is a
park that nothing would wake: without a wake time the card body must name an
`unblock_when: event:<name>` gate.

A park on a future date is answered with one reminder line (`reminder` in the tool's reply): what makes this
card wait, and can it start now? It changes nothing about the park.

### Respawn guard

The dispatcher refuses to re-spawn a ready or review task when its latest ended run recorded a quota/auth/429 error (`blocker_auth`; crashes and rate-limit requeues don't count, a card with no ended run, or whose latest run is a failed spawn, timeout or give-up with a NULL error, is judged on its last failure text, and completion, unblocking a blocked or scheduled card, a manual reclaim or `hermes kanban assign` to another agent clears it). For a ready task it also holds a successful run within the guard window (`recent_success`) and a recent task comment that links to a GitHub PR (`active_pr`). Two cooldowns hold a card without ever counting against it: `rate_limit_cooldown` after a quota-wall requeue and `infrastructure_cooldown` after the host refused to place the worker (no restart-safe systemd scope — see [Workers and systemd cgroups](#workers-and-systemd-cgroups)); both share the `HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS` window (default 300 s). This prevents repeat worker storms on the same bug or task while a human catches up. See the `respawn_guarded` row in the [event reference](#event-reference).

To see why a ready card is not spawning, run `hermes kanban dispatch --dry-run` — the output lists `Guarded (<reason>): <task id>` per held card (and `respawn_guarded`, `rate_limited`, `skipped_locked`, `memory_pressure` with `--json`). The gateway's and the standalone daemon's "dispatcher stuck" warning also names what the last tick held back, e.g. `Last tick held back: active_pr=1`.

`recent_success` and `active_pr` hold the **ready** lane only — they are the inputs to a review handoff, not signals against one. To have a reviewer, closer or other recovery agent pick up a card whose PR is already open, either move it to the review lane with `hermes kanban request-review <id>` (accepted from `ready` as well as `running`; the review-lane spawn is not subject to either guard) or hand the ready card to that agent with `hermes kanban assign <id> <profile>`: a handoff recorded *after* the PR comment — an operator reassign, a reviewer's changes-requested verdict, or a review reopen — lifts `active_pr` for the agent now named on the card, because that PR is exactly what it must work on. Only a change to a *different* agent counts: re-assigning the same agent, unassigning, or the dispatcher's own `kanban.default_assignee` fill-in does not lift the guard, so the assignee that opened the PR is still not re-spawned against it after a crash, reclaim or no-op reassign, and a newer PR comment posted after the handoff guards again. A deliberate re-queue after a success (drag `done→ready`, `unblock`, re-promotion) also lifts `recent_success`, so a manual re-run is never silently held for the whole window.

### Worker process bounds

Two bounds hold a worker's process tree while the worker is alive. The reapers only act once a worker has exited, crashed, been reclaimed, been archived or timed out.

- **`kanban.worker_nproc_limit`** (default `auto`). The spawn preexec lowers `RLIMIT_NPROC` (soft and hard) for the worker and everything it starts. On macOS and Linux this limit counts every process of the **uid**, not just the tree. So it works as a ceiling: worker trees stop forking at that count, and the slots above it stay free for the resident gateways and launchd jobs, which keep the full limit. `auto` = 75% of the inherited soft limit (8,000 of the macOS default `kern.maxprocperuid` 10,666). It never raises the inherited limit. An integer sets it; `0` turns it off. Healthy uid totals measured on the Studio over 521 samples (2026-09-30 to 10-02, outside the storm): p50 1,420, p99 1,815, max 5,516. Whatever value applies is floored at the uid's live count + 512 (threads on Linux, where RLIMIT_NPROC counts them; ACE-AI: 260 processes, 2,629 threads), because `setrlimit` succeeds below the current count and every later fork in the worker would then fail EAGAIN. If that floor reaches the inherited limit, no ceiling is installed.
- **`kanban.worker_max_procs_per_run`** (default `256`). Every dispatcher tick counts each host-local running worker's tree: its session members, plus every process carrying its `HERMES_KANBAN_TASK` and `HERMES_KANBAN_RUN_ID` (which catches children that `setsid` out of the session, such as browser daemons). When a tree is over the cap, the worker is terminated through the owner-identity-checked path, its session and run-tagged escapees are reaped, and the card is blocked `capability` with a `process_cap_exceeded` event and one `--sev warn` page. 256 is 3x the measured p99 of 74, from 207 ten-second samples of 83 live runs, rounded up. Minimum 32; `0` turns it off.

Why both: on 2026-10-01 a scratch bench re-spawned itself 18,818 times over 3.5 h. It took the uid to 10,340 of 10,666 processes, and every fork on the host failed. On 2026-09-29 a worker's pytest leaked 153 headless Chromes. The per-run cap catches a runaway within about two ticks of crossing 256, at the storm's measured growth of about 120 procs/min. The nproc ceiling is the backstop if the dispatcher itself is wedged.

Browsers a worker launches inherit its run env, so they are reaped with the card on every exit path. Put their `--user-data-dir` under the card workspace. Chrome on Linux overwrites its own `/proc/<pid>/environ` window (measured on ACE-AI: 0 of 11 Chrome processes still showed `HERMES_KANBAN_TASK`), so a Chrome process with no run identity in its environment is attributed by the card id in its `--user-data-dir` path, bounded by the run's birth window (with 1 s slack: Linux birth times use an integer boot time) and by ancestry (a helper of an earlier run's browser is not counted). A path match signals only that process, never the process group it sits in. A Linux Chrome whose profile sits outside the card workspace is not reaped with the card.

### Drag-to-delete and bulk delete (dashboard)

The dashboard exposes a **trash drop zone** on the kanban page — drag any card into it to delete the task (cascades through `task_events`, child links, and subscriptions). A confirmation prompt protects against accidents. Bulk delete is also reachable via `DELETE /api/plugins/kanban/tasks` with a JSON body `{"ids": ["t_abc", "t_def", ...]}`.

### Worker visibility endpoints

The dashboard plugin API now exposes these read-only endpoints (plus a run-control verb) for external monitors:

| Endpoint | Returns |
|----------|---------|
| `GET /api/plugins/kanban/workers/active` | Currently spawned workers with PID, agent, task id, started-at, last heartbeat |
| `GET /api/plugins/kanban/runs/{id}` | Single-run detail — task id, status, started/ended, exit code, log path |
| `POST /api/plugins/kanban/runs/{run_id}/terminate` | Terminate a reclaimable run — stops the worker and frees the task for re-dispatch |
| `GET /api/plugins/kanban/inspect` | Combined dispatcher snapshot — backlog, in-progress count vs. `max_in_progress`, recent events |

All of these are gated by the same dashboard plugin auth as the rest of the kanban plugin API.

### Kanban Swarm topology helper

`hermes kanban swarm` creates a durable **Kanban Swarm v1** graph in one shot: a completed root/blackboard card, N parallel worker cards, a verifier card gated on all workers, and a synthesizer card gated on the verifier. Shared swarm context (the "blackboard") is stored as structured JSON comments on the root card so any worker can read it.

```bash
hermes kanban swarm "Design a multi-region failover plan" \
  --workers researcher,architect,sre \
  --verifier reviewer --synthesizer writer
```

The resulting graph is committed atomically: dispatchers and dashboard readers see either no new swarm or the complete topology, never a partially linked root/worker/verifier graph. It then dispatches normally — workers run in parallel, the verifier wakes after they all finish, and the synthesizer wakes after the verifier marks the work clean.

## `/kanban` slash command [#kanban-slash-command]

Every `hermes kanban <action>` verb is also reachable as `/kanban <action>` — from inside an interactive `hermes chat` session **and** from any gateway platform (Telegram, Discord, Slack, WhatsApp, Signal, Matrix, Mattermost, email, SMS). Both surfaces call the exact same `hermes_cli.kanban.run_slash()` entry point that reuses the `hermes kanban` argparse tree, so the argument surface, flags, and output format are identical across CLI, `/kanban`, and `hermes kanban`. The one exception: on a platform with an admin list, a non-admin who holds `kanban` does not get the forms that use files or processes on the machine running Hermes, and cannot have files attached (see [Admins vs Regular Users](../messaging/index.md#admins-vs-regular-users)). You don't have to leave the chat to drive the board.

```
/kanban list
/kanban show t_abcd
/kanban create "write launch post" --assignee writer --parent t_research
/kanban comment t_abcd "looks good, ship it"
/kanban unblock t_abcd
/kanban dispatch --max 3
/kanban specify t_abcd                  # flesh out a triage one-liner into a real spec
/kanban specify --all --tenant engineering  # sweep every triage task in one tenant
```

Quote multi-word arguments the same way you would on a shell — `run_slash` parses the rest of the line with `shlex.split`, so `"..."` and `'...'` both work.

A `/kanban comment` typed in a gateway chat or the browser does not count as a ruling on the card, whoever typed it: the board cannot tell who the sender is, and the reply says so. To rule on a card, tell the agent, or run `hermes kanban comment` in a terminal with the operator token.

### Mid-run usage: `/kanban` bypasses the running-agent guard

The gateway normally queues slash commands and user messages while an agent is still thinking — that's what stops you from accidentally starting a second turn while the first is in flight. **`/kanban` is explicitly exempted from this guard.** The board lives in `~/.hermes/kanban.db`, not in the running agent's state, so reads (`list`, `show`, `context`, `tail`, `watch`, `stats`, `runs`) and writes (`comment`, `unblock`, `block`, `assign`, `archive`, `create`, `link`, …) all go through immediately, even mid-turn.

This is the whole point of the separation:

- A worker blocks waiting on a peer → you send `/kanban unblock t_abcd` from your phone and the dispatcher picks the peer up on its next tick. The blocked worker isn't interrupted — it just stops being blocked.
- You spot a card that needs human context → `/kanban comment t_xyz "use the 2026 schema, not 2025"` lands on the task thread and the *next* run of that task will read it in `kanban_show()`.
- You want to know what your fleet is doing without stopping the orchestrator → `/kanban list --mine` or `/kanban stats` inspects the board without touching your main conversation.

### Auto-subscribe on `/kanban create` (gateway only)

When you create a task from the gateway with `/kanban create "…"`, the originating chat (platform + chat id + thread id) is automatically subscribed to that task's terminal events (`completed`, `blocked`, `gave_up`, `crashed`, `timed_out`). You'll get one message back per terminal event — including the first line of the worker's result summary on `completed` — without having to poll or remember the task id.

```
you> /kanban create "transcribe today's podcast" --assignee transcriber
bot> Created t_9fc1a3  (ready, assignee=transcriber)
     (subscribed — you'll be notified when t_9fc1a3 completes or blocks)

… ~8 minutes later …

bot> ✓ t_9fc1a3 completed by transcriber
     transcribed 42 minutes, saved to podcast/2026-05-04.md
```

Subscriptions survive a task reaching `done` — completion is reversible (a reviewer or controller can reopen a done task), so the origin session keeps getting notified through reopen cycles. They auto-remove on `archived` (the irreversible end state). On boards that never archive, a GC sweep purges subscriptions for tasks that have sat in `done` or `blocked` with no new activity for `kanban.done_sub_retention_days` days (default 30; set 0 to disable), so stale rows don't accumulate forever. If you script a create with `--json` (machine output) the auto-subscribe is skipped — the assumption is that scripted callers want to manage subscriptions explicitly via `/kanban notify-subscribe`.

Dispatcher workers creating tasks through `kanban_create` or `hermes kanban create`
copy the owning task's durable notification subscriptions even without `parents`
dependency links. Destinations, route anchors, and delivery modes are preserved;
a passive subscription is not upgraded to a wake by auto-subscribe. This copies
existing subscriptions independently of `auto_subscribe_on_create`, which controls
adding the current conversation as a new destination. No destination is invented
for a bare CLI session or a worker whose owning task has no subscriptions.

For `kanban_create`, session lineage resolves in this order: explicit `session_id`,
the owning worker task's durable session, request-scoped API origin, then the
current session. A candidate id is stamped only when it has a row in the active
agent's `state.db` `sessions` table; an id that resolves nowhere (a session whose
row was never written, or an id inherited from another process) leaves
`session_id` NULL rather than pointing at a session no database can resolve.
Built-in decomposition also inherits its root's durable session. Session lineage is not itself a notification destination: changing
`session_id` does not replace existing subscriptions; use `notify-subscribe` and
`notify-unsubscribe` to change where events are delivered.

A chat-originated auto-subscribe is created in `notify+wake` mode: on a terminal event the destination agent both receives the passive message **and** takes a real turn, so it can read the board context and reply in its own voice. See [Delivery modes](#delivery-modes) below.

To stop new tasks from automatically subscribing the current chat, set this in
the originating agent's `config.yaml`:

```yaml
kanban:
  auto_subscribe_on_create: false
```

This applies to both the `kanban_create` tool and gateway `/kanban create`.
Task creation still succeeds; the gateway omits the subscription confirmation.
Existing subscriptions and inherited worker subscriptions remain in place. An
idempotent create retry also preserves an existing subscription's delivery
mode instead of replacing it with the automatic default. For a passive
notification on a particular task, explicitly use
`/kanban notify-subscribe <task-id> --platform <platform> --chat-id <chat-id> --delivery-mode notify`;
include `--thread-id <thread-id>` when targeting a thread. Passive `notify`
delivery does not start an agent turn. An explicit `notify+wake` or `wake`
subscription continues to request one.

### Output truncation in messaging

Gateway platforms have practical message-length caps. If `/kanban list`, `/kanban show`, or `/kanban tail` produce more than ~3800 characters of output, the response is truncated with a `… (truncated; use \`hermes kanban …\` in your terminal for full output)` footer. The CLI surface has no such cap.

### Autocomplete

In the interactive CLI, typing `/kanban ` and hitting Tab cycles through the built-in subcommand list (`list`, `ls`, `show`, `create`, `assign`, `link`, `unlink`, `claim`, `comment`, `complete`, `block`, `unblock`, `archive`, `tail`, `dispatch`, `context`, `init`, `gc`). The remaining verbs listed in the CLI reference above (`watch`, `stats`, `runs`, `log`, `assignees`, `heartbeat`, `notify-subscribe`, `notify-list`, `notify-unsubscribe`, `daemon`) also work — they're just not in the autocomplete hint list yet.

## Collaboration patterns

The board supports these eight patterns without any new primitives:

| Pattern | Shape | Example |
|---|---|---|
| **P1 Fan-out** | N siblings, same role | "research 5 angles in parallel" |
| **P2 Pipeline** | role chain: scout → editor → writer | daily brief assembly |
| **P3 Voting / quorum** | N siblings + 1 aggregator | 3 researchers → 1 reviewer picks |
| **P4 Long-running journal** | same agent + shared dir + cron | Obsidian vault |
| **P5 Human-in-the-loop** | worker blocks → user comments → unblock | ambiguous decisions |
| **P6 `@mention`** | inline routing from prose | `@reviewer look at this` |
| **P7 Thread-scoped workspace** | `/kanban here` in a thread | per-project gateway threads |
| **P8 Fleet farming** | one agent, N subjects | 50 social accounts |
| **P9 Triage specifier** | rough idea → `triage` → `hermes kanban specify` expands body → `todo` | "turn this one-liner into a spec'd task" |

## Handing context to follow-up cards (the parent link)

A parent link is not just a scheduling gate — it is the context handoff channel from a **completed** card to a new one. When you create a card with `--parent <done-card-id>`, two things happen:

1. **It's immediately eligible.** `create_task` sets status by parent state: a child whose parents are all `done` is created directly in `ready` — no waiting, no manual promotion. (Children of still-open parents sit in `todo` until `recompute_ready` promotes them when the last parent finishes.)
2. **The parent's handoff rides along.** The worker context assembled for the child (`build_worker_context`, what `kanban_show()` returns) contains a `## Parent task results` section with each parent's completion `summary` and `metadata`, verbatim:

```
## Parent task results
### t_77c26979 (completed just now)
Added exponential backoff with jitter to the retry helper.
_metadata_: `{"changed_files": ["hermes_cli/retry.py", "tests/test_retry.py"], "decisions": ["capped backoff at 60s", "jitter = full"]}`
```

This is why the pattern for follow-up work on a finished card is **a new child card, not reopening the done card**. Completed cards are immutable history — their context flows forward through the parent link. Same-card rework (retry loops on a failing card) is a different mechanism: prior attempts on the *same* card surface as "prior attempts" in that card's own context.

A worktree or branch alone is not a substitute: repo state tells the follow-up worker *what* the code looks like, but not *why* — the decisions, tests run, and files touched live in the parent's structured handoff, not in git. Evidence that didn't exist when the parent completed (e.g. a CI log that failed later) belongs in the new card's **body**.

```bash
# Implementation card t_impl is done. CI fails two hours later.
hermes kanban create "Fix CI failure from t_impl: test_retry flakes on 3.11" \
    --assignee coder \
    --parent t_impl \
    --body "$(cat <<'EOF'
CI run #4812 failed after t_impl merged.
Log excerpt: FAILED tests/test_retry.py::test_backoff_jitter - TimeoutError
Acceptance: tests/test_retry.py green on 3.11 and 3.12 in CI.
Use a fresh worktree/branch; do not force-push the original branch.
EOF
)"
```

The remediation worker spawns with the original card's summary and metadata (changed files, decisions) already in context, plus the fresh evidence you put in the body.

### Reconciling colliding worker branches

In engineering pipelines (P1/P2 with worktrees), two workers' branches can
conflict when merged. Don't let either worker self-adjudicate — the colliding
agent lacks its peer's context and reliably overwrites the other side or
abandons its own. Instead, create a reconciliation card assigned to a **third,
neutral agent** with **both** conflicted cards linked as parents: the parent
links carry both sides' completion summaries into the reconciler's context, so
it receives both diffs *and* both intents. The bundled
[`agent-merge-conflict-arbiter` optional skill](https://github.com/NousResearch/hermes-agent/blob/main/optional-skills/autonomous-ai-agents/agent-merge-conflict-arbiter/SKILL.md)
gives that worker the full procedure: classify each conflicted hunk, resolve
impartially, verify, and hand back a summary naming every decision.

### Collision hotspots in parallel campaigns

In wide campaigns some files become collision magnets: many workers each add a
little to the same file, nobody owns keeping it small, and it turns into the
site of constant merge conflicts. The mitigation is a comment convention, not a
new primitive. A worker that notices its diff keeps colliding with siblings in
one file — or that a file it touches keeps appearing in other cards' recent
comments — should not silently pile on. Instead it leaves a comment on its own
card with a recognizable prefix:

```
hotspot: hermes_cli/kanban_db.py — third conflicting edit to the dispatch loop this wave
```

and repeats the flag in its completion `metadata`. Orchestrators (or humans
reviewing the board) who see **two or more `hotspot:` comments naming the same
path** should create a dedicated refactor/decomposition card for that file
**before** queuing more work that touches it — splitting the magnet file is
cheaper than reconciling every future collision it would cause. For conflicts
that have *already* happened, use the reconciliation-card pattern above with
the `agent-merge-conflict-arbiter` optional skill; hotspot flagging is the upstream fix that keeps
the reconciler from becoming a standing lane.

## Multi-tenant usage

When one specialist fleet serves multiple businesses, tag each task with a tenant:

```bash
hermes kanban create "monthly report" \
    --assignee researcher \
    --tenant business-a \
    --workspace dir:~/tenants/business-a/data/
```

Workers receive `$HERMES_TENANT` and namespace their memory writes by prefix. The board, the dispatcher, and the agent definitions are all shared; only the data is scoped.

## Desktop notifications

The Desktop app's Kanban plugin surfaces the same terminal events natively — no gateway platform required. While the Kanban board's live event socket is connected, each `completed`, `blocked`, `gave_up`, `crashed`, `timed_out`, or routed-to-triage (`block_loop_detected`) event raises an in-app toast with the worker's handoff (summary, block reason, or error) and an "Open Kanban" action. When you're away from the Hermes window, the same event also fires a native OS notification (gated by **Settings ▸ Notifications ▸ Plugin notifications**), so a task hitting a blocker while you're in another app still reaches you.

Coverage window: desktop notifications ride the live event stream, so they fire only while the app is running with the Kanban plugin enabled. Events that land while the app is closed are not replayed as notifications on next launch — use a gateway subscription (below) for delivery that must survive the app being closed.

## Gateway notifications

When you run `/kanban create …` from the gateway (Telegram, Discord, Slack, etc.), the originating chat is automatically subscribed to the new task. The gateway's background notifier polls `task_events` every few seconds and delivers one message per terminal event (`completed`, `blocked`, `gave_up`, `crashed`, `timed_out`) to that chat. Completed tasks also send the first line of the worker's `--result` so you see the outcome without having to `/kanban show`.

You can manage subscriptions explicitly from the CLI — useful when a script / cron job wants to notify a chat it didn't originate from:

```bash
hermes kanban notify-subscribe t_abcd \
    --platform telegram --chat-id 12345678 --thread-id 7 \
    --chat-type group --delivery-mode notify+wake
hermes kanban notify-list
hermes kanban notify-unsubscribe t_abcd \
    --platform telegram --chat-id 12345678 --thread-id 7
```

A subscription removes itself automatically once the task reaches `done` or `archived`; no cleanup needed.

When the board lives on another computer (see the board move above), the gateway asks that computer over ssh, with a time limit of two minutes a question. A question that gets no answer loses nothing: what the board's home claimed for the gateway stays marked on the board as a batch nobody settled, and the next tick that gets an answer delivers it, also after a gateway restart, so a line can arrive twice and never not at all. After three ticks without an answer the gateway logs one error, and after five minutes of silence it sends one page (through `scripts/notify.py`, where the computer has it); notifications and wakes for cards on that board resume when the home answers. A home that answers may still leave something out, and what it leaves out is the smallest thing that failed: one card's subscription or one event row that cannot be read or sent, or a whole board that will not open or that another writer holds. Its answer names it, everything else is delivered (the other cards of that board too), and the gateway reports it the same way, one error after three answers without it and one page after five minutes; a row left out is asked for again on every tick and delivered once it is repaired. A move under way is not counted as silence; it is paged when it has lasted an hour. The owner of a card with no subscribed chat is woken as before: the scan for that runs on the board's home too, and a scan the home does not answer, or a row or board that scan leaves out, is reported and paged the same way. The scan stops after half the time limit and answers with how far it came, so a slow one goes on at the next tick. Owner wakes the gateway holds while the home is silent or the board moves are kept until they are delivered or their card is gone, however long that takes, also after the board is back, and the page says how many it holds. What is still owed behind a board's place in its events (a row its home could not read, a board seen and not read yet) is saved with that place: it survives a gateway restart and is read again wherever the board is. Files a handoff names are files of the board's home: a gateway on another computer posts the line and uploads none of them. A wake parked for a busy owner waits for the owner's lane or its time limit; it is not dropped on the word of the board copy left on the gateway's computer.

[Board-wake children](#board-wake-children) stay with the gateway when the board moves away, also those of a type placed on the pool. The board's home says which events a child may take, and it makes the board writes of the child's verdict, under the stop files and row switches of the gateway's computer. This needs `records.owed_wakes: 'on'` on both computers, because a child's claim is then a row on the board; otherwise no child starts and every event wakes its chat. The child's own shell can use `hermes kanban show`, `runs`, `attachments` and `comment` for the card of its event and nothing else: the gateway has a grant for that card minted on the home right before the child starts, good for 50 minutes, and the home checks it on every call. Every other subagent is still refused. Two kinds of verdict are not carried out on another computer and go to the chat with the child's reading: an approve, and the actions of `wide_actions`. Each step is an ssh call, so an event takes longer than with the board here.

When an agent runs `notify-subscribe` from inside a gateway chat (through its terminal tool) and the
target is that same chat (and topic), a missing `--user-id` is filled with the sender of the turn. In groups with
`group_sessions_per_user` (the default), that keeps the wake in the participant's own session instead
of a second, shared one. Subscriptions to any other chat or topic never take the caller's id, and
neither does one given an explicit `--user-id-alt`.

Without `--thread-id`, the subscription targets the caller's own topic when it subscribes its own chat
from inside a gateway session. Otherwise it takes the thread of this task's existing subscription to the
same chat; when several exist, it takes the lowest thread id and names the others on stderr. A Telegram
DM target with nothing to infer from warns that the ping goes to the DM root.
`notify-unsubscribe` without `--thread-id` removes the matching row the same way: the chat's root-lane
subscription when there is one, else the caller's own topic, else the chat's only threaded subscription.

**Discord threads under `profile_routes`:** when the gateway multiplexes agents and routes a *channel*
to an agent, a subscription created from the CLI for a *thread* in that channel needs the thread's route
anchors, or the notifier cannot match it to any route and skips it (logged once at WARNING). Pass them
explicitly — `--parent-chat-id <channel id>` and, for Discord, `--guild-id <guild id>`:

```bash
hermes kanban notify-subscribe t_abcd \
    --platform discord --chat-id <thread id> --thread-id <thread id> --chat-type thread \
    --parent-chat-id <channel id> --guild-id <guild id> --delivery-mode notify+wake
```

Subscriptions created from inside the chat (`/kanban create`, `kanban_create`) record these anchors automatically.
A Telegram forum topic, or a Slack DM thread, lives inside its own chat (`chat_id` is the group or DM, not
the thread), so it needs no `--parent-chat-id`: the notifier matches it against the route that names that chat.
That needs a stated `--chat-type` (`dm`, `group` or `channel`; the gateway records it for you). A row without one
may store the thread's own id as `chat_id`, so it still needs `--parent-chat-id` to reach a channel route.

### Delivery modes

`--delivery-mode` controls **how** the notifier reacts to a terminal event. Every subscription is in one of three modes (`notify` is the default and the original behavior):

| Mode | Passive message | Wakes the agent | Use it when |
|------|-----------------|-----------------|-------------|
| `notify` | yes | no | You just want a heads-up message in the chat (default). |
| `notify+wake` | yes | yes | You also want the destination agent to take a real turn — read the board context and reply in its own voice. Chat-originated auto-subscribes use this. |
| `wake` | no | yes | You only want the agent to act on the event, with no separate ping. |

For `notify+wake`, delivery completes only once the wake is admitted to the adapter's turn queue as well as the passive ping being sent. Missing handlers, rejected routes, and full queues are retried on later notifier ticks without expiring the subscription. Sent pings are checkpointed separately in SQLite, so a rejected wake does not repeat an already checkpointed ping. `notify` remains passive and never starts a turn. Admission is not a guarantee of model execution or a successful reply; normal turn gates still apply. This is not exactly-once delivery: a process crash between a send and its checkpoint can repeat the ping, and the existing claim-before-delivery cursor is not a crash-recoverable queue.

A "wake" forges a synthetic inbound message to the destination gateway agent so it takes a normal turn (reads the comment + result, reasons, replies) instead of getting a one-line passive notification. It only fires when the notifier runs inside a live gateway process; otherwise a `notify+wake` subscription still delivers its passive message, while a `wake`-only subscription does nothing in that process.

Nobody typed a wake turn, so it runs unattended: a command that would ask for approval resolves from `approvals.unattended_mode` (default `deny`) instead of posting an approval card to the chat, and it cannot merge a PR, write through `gh api`, publish a release or push to `main`/`master` on its own. Pushing a work branch still runs. A message you send into the running wake turn makes it attended again. Turns a background process's notification or a delegation's result starts are treated the same way, so a wake turn cannot hand the write to one of those, and neither can a `hermes chat -q` it runs or a Kanban worker (under `approvals.single_query_mode: deny`). See [Remote repository writes with nobody present](../security.md#remote-repository-writes-with-nobody-present).

**Which events wake.** The ones that return a task outcome or require orchestration attention: `completed`, `blocked`, `gave_up`, `crashed`, `timed_out`, `review_requested` (a worker finished the implementation and handed off via `kanban_request_review`) and `block_loop_detected` (the task was routed to `triage` after repeated blocks). `status`, `archived` and `unblocked` are delivered but never wake — they are bookkeeping transitions, not attention signals. When a `completed` or `review_requested` event carries a summary, that handoff rides the wake turn, so the woken agent sees what the worker actually did.

`--chat-type` (`dm` | `group` | `channel` | `thread`) records the originating chat's type so a woken turn resolves the operator's **real** session: `build_session_key` keys groups, channels, and threads differently from DMs, so an inaccurate `chat_type` would route the wake into a separate, context-less session. The `/kanban` auto-subscribe and slash-command paths capture this automatically — you only set it by hand when subscribing a chat from a script or cron. Omit it to leave an existing subscription unchanged (new subscriptions default to `dm`).

### Multi-agent setups: delivery is agent-owned [#multi-profile-setups-delivery-is-profile-owned]

In a one-gateway-per-agent deployment (one dispatcher, separate gateway
processes for `writer`, `admin`, etc. — see the [multi-gateway
guide](./kanban-multi-gateway.md)),
dispatch and delivery have separate owners:

- **Dispatch stays single-owner.** Exactly one gateway keeps
  `kanban.dispatch_in_gateway: true` and runs the dispatcher; every other
  gateway sets it to `false`.
- **Notification delivery is agent-owned.** Every gateway — including
  non-dispatch ones — runs the notifier and polls only subscriptions stamped
  with an agent whose platform adapters it hosts. A task created from the
  `writer` agent's Telegram gets its `completed`/`blocked` message delivered
  by the `writer` gateway, even though the `default` gateway did the
  dispatching.
- **Multiplex agents pinned by `gateway.profile_routes`** can use the primary
  adapter when the subscription's persisted platform, chat, thread, scope and
  parent-channel anchors resolve to that exact served agent through
  `gateway.profile_routes` and the agent holds no adapter of its own for the
  subscription's platform. A connected secondary adapter for that platform
  remains authoritative; adapters the agent runs on *other* platforms do not
  block delivery (the shared bot is the only credential serving the pinned
  chat, for inbound turns and notifications alike). Unmatched, reassigned,
  disabled or ambiguous routes remain undelivered and retryable. Old rows
  missing required routing anchors are not guessed into an agent. Wake turns keep
  the destination agent's runtime scope and the authorized transport.
- **Stateless (`api_server`) subscriptions** carry a raw session id, which no
  `profile_routes` entry can anchor (there is no chat/thread/guild discriminator
  on a session). A served agent is authorized exactly when the subscription's
  session lives in that agent's own `state.db` — the shared listener mirrors
  `/p/<profile>/`, so the session store is the ownership proof, never the
  platform. The wake then runs in that agent's runtime scope and resumes that
  exact session in-process, so no second listener and no secondary
  `API_SERVER_KEY` is involved. A session that is unknown, stamped for another
  agent, or owned by an unserved agent stays undelivered and retryable, and
  the default agent's own `api_server` subscriptions are unaffected.
- **Legacy subscriptions** created before agent stamping (no
  `notifier_profile` on the row) are delivered only by the gateway that holds
  the actual dispatcher singleton lock, so two gateways never race for them.

Duplicate delivery across gateways is prevented by the atomic per-event claim
in the board DB. No relays, credential sharing, or extra dispatchers are
needed — each agent's gateway simply delivers through its own adapters.

## Runs — one row per attempt

Canonical workers execute through the assigned agent's gateway owner. The local
transport carries the dispatcher's exact board database path, including custom
paths and shared boards assigned to another agent; it does not create a separate
transcript writer. The owner validates the task/run/claim and freezes its policy.

If the owner or managed worker disappears with an **unknown** admission while the
interpreter the owner bound to the attempt (its `worker_bound` event) may still be
running, the card keeps its run and claim: expired claims, stale heartbeats and
runtime limits do not reexecute that ambiguous attempt, and an unavailable owner
ledger also pauses reclaim. Once that bound interpreter is itself dead, nothing can
still be running the attempt, so the crash sweep reclaims it like any dead worker:
the run closes as crashed and the card returns to `ready` (or `review`) under the
normal crash budget, which can re-execute effects the lost attempt already had.
A run that never bound an interpreter is released the same way once its owner has
settled the admission (a lost card attempt's admission settles `interrupted`):
when every worker pid recorded for the run is dead, or, with none recorded, once
its claim has expired, the run closes as crashed (reclaimed if its claim had already
lapsed) and the card returns to `ready`
under the same crash budget. Resolving an unknown admission explicitly
(`prompt.resolve_unknown` with its admission ID and execution generation) settles
it the same way, so it can lead to another attempt. To avoid that, inspect the
effects and complete or block the card first; unblock a blocked card only when a
new attempt is intended. Confirmed timeouts and provider rate-limit results retain their ordinary
retry/failure-accounting behavior.

A task is a logical unit of work; a **run** is one attempt to execute it. When the dispatcher claims a ready task it creates a row in `task_runs` and points `tasks.current_run_id` at it. When that attempt ends — completed, blocked, crashed, timed out, spawn-failed, reclaimed — the run row closes with an `outcome` and the task's pointer clears. A task that's been attempted three times has three `task_runs` rows.

Why two tables instead of just mutating the task: you need **full attempt history** for real-world postmortems ("the second reviewer attempt got to approve, the third merged"), and you need a clean place to hang per-attempt metadata — which files changed, which tests ran, which findings a reviewer noted. Those are run facts, not task facts.

Runs are also where **structured handoff** lives. When a worker completes a task (via `kanban_complete(...)`) it can pass:

- `summary` (tool param) / `--summary` (CLI) — human handoff; goes on the run; downstream children see it in their `build_worker_context`.
- `metadata` (tool param) / `--metadata` (CLI) — free-form JSON dict on the run; children see it serialized alongside the summary.
- `result` (tool param) / `--result` (CLI) — short log line that goes on the task row (legacy field, kept for back-compat).

Downstream children read the most recent completed run's summary + metadata for each parent. Retrying workers read the prior attempts on their own task (outcome, summary, error) so they don't repeat a path that already failed.

```
# What a worker actually does — a tool call, from inside the agent loop:
kanban_complete(
    summary="implemented token bucket, keys on user_id with IP fallback, all tests pass",
    metadata={"changed_files": ["limiter.py", "tests/test_limiter.py"], "tests_run": 14},
    result="rate limiter shipped",
)
```

The same handoff is reachable from the CLI when you (the human) need to close out a task a worker can't — e.g. a task that was abandoned, or one you marked done manually from the dashboard:

```bash
hermes kanban complete t_abcd \
    --result "rate limiter shipped" \
    --summary "implemented token bucket, keys on user_id with IP fallback, all tests pass" \
    --metadata '{"changed_files": ["limiter.py", "tests/test_limiter.py"], "tests_run": 14}'

# Review the attempt history on a retried task:
hermes kanban runs t_abcd
#   #  OUTCOME       PROFILE           ELAPSED  STARTED
#   1  blocked       worker               12s  2026-04-27 14:02
#        → BLOCKED: need decision on rate-limit key
#   2  completed     worker                8m   2026-04-27 15:18
#        → implemented token bucket, keys on user_id with IP fallback
```

Runs are exposed on the dashboard (Run History section in the drawer, one coloured row per attempt) and on the REST API (`GET /api/plugins/kanban/tasks/:id` returns a `runs[]` array). `PATCH /api/plugins/kanban/tasks/:id` with `{status: "done", summary, metadata}` forwards both to the kernel, so the dashboard's "mark done" button is CLI-equivalent. `task_events` rows carry the `run_id` they belong to so the UI can group them by attempt, and the `completed` event embeds the first-line summary in its payload (capped at 400 chars) so gateway notifiers can render structured handoffs without a second SQL round-trip.

**Bulk close caveat.** `hermes kanban complete a b c --summary X` is refused — structured handoff is per-run, so copy-pasting the same summary to N tasks is almost always wrong. Bulk close *without* `--summary` / `--metadata` still works for the common "I finished a pile of admin tasks" case.

**Dependency refusal on complete names the parents.** `kanban_complete` / `hermes kanban complete` / the dashboard's "mark done" and "request review" actions (single and bulk) on a card whose direct parent is not `done`/`archived` (a parent reopened mid-run, or an edge that predates the running-child refusal) reports `unsatisfied parent dependencies: t_… (todo)` instead of the generic "unknown id, stale run, or already terminal" text; the card stays in-flight. `kanban_show` lists the same parents under `unsatisfied_parents`, and `hermes kanban show` / `hermes kanban diagnostics` / the dashboard raise a `running_with_open_parents` warning on a running card in that state. Finish the parent or `hermes kanban unlink <parent> <child>`; there is no force path through the dependency gate.

**Live-claim guard on complete.** A `running` task whose worker holds a live claim is only completed by that worker (`kanban_complete` from inside the run) or by an explicit operator override: `hermes kanban complete <id> --force` and the dashboard's "mark done" action. A claim-less `hermes kanban complete <id>` or an orchestrator session's `kanban_complete` is refused with a pointer to `--force` / `hermes kanban reclaim`, so a second session can no longer close a live worker's run underneath it. Completing `ready`, `blocked` or `review` cards without a claim is unchanged.

**Reclaimed runs from status changes.** If you drag a running task off `running` in the dashboard (back to `ready`, or straight to `todo`), or archive a task that was still running, the in-flight run closes with `outcome='reclaimed'` rather than being orphaned. The `task_runs` row is always in a terminal state when `tasks.current_run_id` is `NULL`, and vice versa — that invariant holds across CLI, dashboard, dispatcher, and notifier.

**Synthetic runs for never-claimed completions.** Completing or blocking a task that was never claimed (e.g. a human closes a `ready` task from the dashboard with a summary, or a CLI user runs `hermes kanban complete <ready-task> --summary X`) would otherwise drop the handoff. Instead the kernel inserts a zero-duration run row (`started_at == ended_at`) carrying the summary / metadata / reason so attempt history stays complete. The `completed` / `blocked` event's `run_id` points at that row.

**Live drawer refresh.** When the dashboard's WebSocket event stream reports new events for the task the user is currently viewing, the drawer reloads itself (via a per-task event counter threaded into its `useEffect` dependency list). Closing and reopening is no longer required to see a run's new row or updated outcome.

### Forward compatibility

Two nullable columns on `tasks` are reserved for v2 workflow routing: `workflow_template_id` (which template this task belongs to) and `current_step_key` (which step in that template is active). The v1 kernel ignores them for routing but lets clients write them, so a v2 release can add the routing machinery without another schema migration.

## Event reference

Every transition appends a row to `task_events`. Each row carries an optional `run_id` so UIs can group events by attempt. Kinds group into three clusters so filtering is easy (`hermes kanban watch --kinds completed,gave_up,timed_out`):

**Lifecycle** (what changed about the task as a logical unit):

| Kind | Payload | When |
|---|---|---|
| `created` | `{assignee, status, parents, tenant}` | Task inserted. `run_id` is `NULL`. |
| `promoted` | — | `todo → ready` because all parents hit `done`. `run_id` is `NULL`. |
| `claimed` | `{lock, expires, run_id}` | Dispatcher atomically claimed a `ready` task for spawn. |
| `completed` | `{result_len, summary?}` | Worker wrote `--result` / `--summary` and task hit `done`. `summary` is the first-line handoff (400-char cap); full version lives on the run row. If `complete_task` is called on a never-claimed task with handoff fields, a zero-duration run is synthesized so `run_id` still points at something. |
| `blocked` | `{reason, kind, recurrences}` | Worker or human flipped the task to `blocked`. `kind` is the typed block reason (`needs_input`, `capability`, `transient`, or `null` for a generic block); `recurrences` is the unblock-loop counter. A `kind=dependency` block with no incomplete parent is refused instead: use `kind=deferred` with `until` for a time wait, or `kind=needs_input` for a ruling. Older boards may still carry `requested_kind: dependency`, `rekind_reason: no_open_parent` payloads from the former silent re-kind; the needs-input pager does not page those while they stay `blocked`. Synthesizes a zero-duration run when called on a never-claimed task with `--reason`. |
| `dependency_wait` | `{reason, kind}` or `{reason: parent_not_done, demoted: true, parent}` | Worker blocked with `kind=dependency` while at least one parent is still open — the task is only waiting on another task, so it routes to `todo` (parent-gated, auto-promoted) instead of `blocked` and no recurrence is counted. No human needed. Also emitted when `link`/`kanban_link` puts a `ready` child under a parent that is not `done`: the child drops back to `todo` and this event records why (the `ready → running` claim re-checks parents, so nothing can run it until the parent completes or the link is removed with `hermes kanban unlink`). |
| `block_loop_detected` | `{reason, kind, recurrences, limit}` | A task was unblocked and re-blocked for the same reason `BLOCK_RECURRENCE_LIMIT` times (default 2). Instead of landing in `blocked` again — where a cron would keep unblocking it — it routes to `triage` for orchestration attention, breaking the unblock↔re-block loop. |
| `unblocked` | — | `blocked`/`scheduled` → `ready` (or `todo` if parents are still open), either manually, via `/unblock`, or by the dispatcher when a scheduled park's wake time passes (a `schedule_elapsed` event with payload `{wake_at, woken_at}` follows it). Resets the dispatcher's `consecutive_failures` but deliberately preserves `block_recurrences` so the loop breaker keeps its memory. `run_id` is `NULL`. |
| `archived` | — | Hidden from the default board. If the task was still running, carries the `run_id` of the run that was reclaimed as a side effect. |

**Edits** (human-driven changes that aren't transitions):

| Kind | Payload | When |
|---|---|---|
| `assigned` | `{assignee}` | Assignee changed (including unassignment). |
| `edited` | `{fields}` | Title or body updated. |
| `reprioritized` | `{priority}` | Priority changed. |
| `attachment_read` | `{attachment_id, by, session, user?}` | An attachment's bytes were handed out: `kanban_attachment_read` (one event per call, so one per range) or a dashboard download. `by` is the reader's profile, or `dashboard` for a download; `session` is the session id of the writing process or `null`; `user` is the name of the person signed in to the dashboard, present only when one is. A refused or missing read writes none. |
| `status` | `{status}` | Dashboard drag-drop wrote a status directly (e.g. `todo → ready`). Carries the `run_id` of the run that was reclaimed when dragging off `running`; otherwise `run_id` is NULL. |

**Worker telemetry** (about the execution process, not the logical task):

| Kind | Payload | When |
|---|---|---|
| `spawned` | `{pid}` | Dispatcher successfully started a worker process. |
| `worker_registered` | `{pid, started_at}` | The dispatcher died after starting the worker but before recording its pid, so the worker recorded it itself before its first model call. Liveness checks then see it and an expired claim is extended instead of spawning a second worker. A worker whose run was reclaimed before it got that far exits without working the card. |
| `heartbeat` | `{note?}` | Worker called `hermes kanban heartbeat $TASK` to signal liveness during long operations. |
| `reclaimed` | `{stale_lock}` | Claim TTL expired without a completion; task goes back to `ready`. An automatic reclaim counts as one non-successful attempt toward the `gave_up` breaker (a claim that never spawned a worker would otherwise loop claim → reclaim → claim forever); an operator `reclaim` resets the counter instead. A lapsed REVIEW claim (`retry_status: review`) goes back to `review` and is never counted. An operator review lease (a `claim --review` with no worker) that runs out is reclaimed to `review` like any other lapsed review claim; it is no longer extended for a pending land. Since the retired lander (hermes-agent#635) no land-intent source exists, `land_intent` always returns None, so no card is TERMINAL-PENDING and no `claim_extended` with `reason: terminal_pending` or `terminal-pending` receipt is written. The owner wake withholds that lapse's `stuck` wake with a `review-lease-lapse` receipt (`notify_suppressed`), because no worker existed to be stuck (`hermes_cli/kanban_terminal_pending.py`, `gateway/kanban_owner_wake.py`). |
| `crashed` | `{pid, claimer, exit_kind?, exit_code?, worker_output?}` | Worker PID no longer alive but TTL hadn't expired yet. `worker_output` is the tail of the worker's own log (its final response or the rendered provider error, chrome stripped, ≤ 400 chars) and is also appended to the task's `last_failure_error`, so the board shows *why* instead of only the exit code. |
| `timed_out` | `{pid, elapsed_seconds, limit_seconds, sigkill}` | `max_runtime_seconds` exceeded; dispatcher SIGTERM'd (then SIGKILL'd after 5 s grace) and re-queued. |
| `process_cap_exceeded` | `{pid, procs, cap, top, terminated, sigkill, session_groups_reaped, env_escapees_reaped}` | The live worker's process tree exceeded `kanban.worker_max_procs_per_run`. Dispatcher terminated the worker, reaped its tree and blocked the card `capability`. `top` names the three most common commands. |
| `stale` | `{elapsed_seconds, last_heartbeat_at, heartbeat_age_seconds, timeout_seconds, pid, terminated}` | Task ran longer than `kanban.dispatch_stale_timeout_seconds` (default 4 h) AND no `kanban_heartbeat` arrived in the last hour. Dispatcher SIGTERM'd the host-local worker (if any), reset the task to `ready` for re-dispatch. Does NOT tick the failure counter (stale is dispatcher-side absence detection, not a worker fault). Workers running long operations should call `kanban_heartbeat` at least once an hour to avoid this. |
| `reconciled` | `{reason, claim_lock, claim_expires, worker_pid}` | Orphaned-card reconciliation: the card was `running` with broken claim bookkeeping (`claim_lock` or `claim_expires` NULL — crash mid-claim, manual SQL, DB restore) and no live worker, so none of the TTL/crash/stale paths could ever recover it. The dispatcher requeued it to `ready` with an explanatory comment. Gated by `kanban.reconcile_orphans` in config.yaml (default `true`). |
| `respawn_guarded` | `{reason}` | Dispatcher refused to re-spawn this ready or review task this tick. Reasons: `infrastructure_cooldown` (the host refused the last spawn — no restart-safe systemd scope — and the cooldown has not elapsed; never counted against the card), `rate_limit_cooldown` (the last run hit a quota wall; same cooldown, never counted), `blocker_auth` (the latest ended run — or, with none, the card's last failure — recorded a quota/auth/429 error that has not been cleared; crashes and rate-limit requeues don't count. It does not expire: it lifts when a newer run ends without such an error (a failed spawn, timeout or give-up with a NULL error still falls back to the last failure) or the stamp is cleared by completion, unblocking a blocked or scheduled card, a manual reclaim or reassignment to another agent), `recent_success` (ready lane only: a completed run happened in the last hour — wait for review before re-running), `active_pr` (ready lane only: a GitHub PR URL appears in a recent comment — a prior worker already opened a PR). The task stays in its lane; the next tick gets another chance to spawn. A guarded tick is not a failure: `consecutive_failures` and the `gave_up` breaker only advance on real spawn or run failures. |
| `spawn_failed` | `{error, failures}` | One spawn attempt failed (missing PATH, workspace unmountable, …). Counter increments; task returns to `ready` for retry. |
| `skipped_nonspawnable` | `{assignee}` | Dispatcher refused to spawn because the assignee agent does not exist in this home (or is not in `kanban.dispatch_profiles`, or a plugin runs it elsewhere). Written once per card — repeated only when another event landed in between — so `show`/`tail` name the missing agent without a row per tick. The card stays in `ready`; reassign it or install the agent. |
| `protocol_violation` | `{pid, claimer, exit_code, protocol_violation, worker_output?}` | Worker exited successfully while the task was still `running`, usually because it answered without a terminal board call (`kanban_complete`, `kanban_request_review` or `kanban_block`). Emitted on every violation (the payload's `protocol_violation: true` marker is copied into the run metadata and feeds the violation-only retry budget). Below the budget — up to `_PROTOCOL_VIOLATION_FAILURE_LIMIT` (default 3) *consecutive* violations, per-task `max_retries` overriding — the task simply returns to `ready` for another attempt; when the streak reaches the bound the dispatcher also emits `gave_up` and auto-blocks. `worker_output` carries the worker's own last printed text (usually its explanation of why it stopped), also folded into `last_failure_error` and shown to the retry worker as the prior-attempt error. |
| `gave_up` | `{failures, effective_limit, limit_source, error, terminal_provider?}` | Circuit breaker fired after N consecutive non-successful attempts. Task auto-blocks with the last error. The effective limit resolves as task `max_retries`, then dispatcher `failure_limit` / `kanban.failure_limit`, then the built-in default. `terminal_provider: true` means the worker exited `78` on a provider error a retry cannot fix (credential revoked, model gone) — including a startup credential failure that explicitly requires re-login (`hermes auth` / `setup`), which exits `78` before the first turn; other startup failures exit `1` — and the breaker fired on that first attempt, sticky, regardless of the limit. |

`hermes kanban tail <id>` shows these for a single task. `hermes kanban watch` streams them board-wide.

## Out of scope

Kanban is deliberately single-host. `~/.hermes/kanban.db` is a local SQLite file and the dispatcher spawns workers on the same machine. Running a shared board across two hosts is not supported — there's no coordination primitive for "worker X on host A, worker Y on host B," and the crash-detection path assumes PIDs are host-local. If you need multi-host, run an independent board per host and use `delegate_task` / a message queue to bridge them.
