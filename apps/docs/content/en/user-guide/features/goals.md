---
sidebar_position: 16
title: "Persistent Goals"
description: "Set a standing goal and let Hermes keep working across turns until it's done. Our take on the Ralph loop."
---

# Persistent Goals (`/goal`)

`/goal` gives Hermes a standing objective that survives across turns. After a turn, a lightweight judge model checks whether the goal is satisfied by the latest response together with progress recorded on earlier turns. If not, Hermes automatically feeds a continuation prompt back into the same session and keeps working — until the goal is achieved, you pause or clear it, or the turn budget runs out.

It's our take on the **Ralph loop**, directly inspired by [Codex CLI 0.128.0's `/goal`](https://github.com/openai/codex) by Eric Traut (OpenAI). The core idea — keep a goal alive across turns and don't stop until it's achieved — is theirs. The implementation here is independent and adapted to Hermes' architecture.

## When to use it

Use `/goal` for tasks where you want Hermes to iterate on its own without you re-prompting every turn:

- "Fix every lint error in `src/` and verify `ruff check` passes"
- "Port feature X from repo Y, including tests, and get CI green"
- "Investigate why session IDs sometimes drift on mid-run compression and write up a report"
- "Build a small CLI to rename files by their EXIF dates, then test it against the photos/ folder"

Tasks where the agent does one turn and stops don't need `/goal`. Tasks where *you'd otherwise have to say "keep going" three times* are where this shines.

## Goals vs Kanban: which one do I want?

`/goal` and [Kanban](./kanban) both keep Hermes working without you re-prompting, so it's tempting to assume one flows into the other. It doesn't — the boundary is sharp:

- **`/goal` is single-session.** The loop feeds continuation prompts back into *this* conversation until the judge says done. Setting a goal never creates a kanban card, never assigns work to another agent, and never fans out. There is no handoff to the board, implicit or otherwise.
- **Kanban is a board of many tasks.** Each card is dispatched to its own worker process with its own session. Cards, dependencies, assignees, and handoffs live on the board — not in `/goal`.
- **The overlap is deliberate, and small.** A kanban card created with `--goal` runs the same Ralph-style continuation engine as `/goal` — but *inside that one card's worker session*. It borrows the engine, not the board. See [Goal-mode cards](./kanban#goal-mode-cards---goal).

| You want | Reach for |
|---|---|
| Keep iterating on one task in this chat until it's done | `/goal <text>` |
| Many independent tasks, with dependencies, handoffs, or multiple agents | [Kanban](./kanban) — `hermes kanban create …` |
| One card on the board that should keep iterating until its acceptance criteria are met | A kanban card with `--goal` |

:::note
If you want work on the board, put it there yourself (`hermes kanban create …`) — `/goal` won't do it for you. The reverse is also true: pausing, resuming, or clearing a goal in this chat never creates, claims, or moves a kanban card.
:::

## Quick start

```
/goal Fix every failing test in tests/hermes_cli/ and make sure scripts/run_tests.sh passes for that directory
```

What you'll see:

1. **Goal accepted** — `⊙ Goal set (20-turn budget): <your goal>`
2. **Turn 1 runs** — Hermes starts working as if you'd sent the goal as a normal message.
3. **Judge runs** — after the turn, the judge model decides `done`, `continue`, `wait`, `needs_user`, `needs_external`, or `blocked`.
4. **Loop fires if needed** — if `continue`, you'll see `↻ Continuing toward goal (1/20): <judge's reason>` and Hermes takes the next step automatically. In the gateway this line is not posted to chat unless `goals.announce_continuations` is on.
5. **Terminates** — eventually you see either `✓ Goal achieved: <reason>` or `⏸ Goal paused — N/20 turns used`.

## Commands

| Command | What it does |
|---|---|
| `/goal <text>` | Set (or replace) the standing goal. Kicks off the first turn immediately so you don't need to send a separate message. On a messaging platform, a `/goal` sent as the caption of a photo or file keeps that attachment on the kickoff turn. |
| `/goal -- <text>` | Set goal text that starts with a control word (`/goal -- pause the nightly cron`). Without `--`, `resume`/`continue`/`unpause`/`pause`/`status`/`show`/`unwait` followed by words run the control command and ignore the rest. |
| `/goal draft <text>` | Draft a structured completion contract from a plain-language objective, then set it. See [Completion contracts](#completion-contracts). |
| `/goal show` | Print the active goal's completion contract. |
| `/goal` or `/goal status` | Show the current goal, its status, and turns used. |
| `/goal pause` | Stop the auto-continuation loop without clearing the goal. |
| `/goal resume [N]` or `/goal continue [N]` | Keep the current turn count and remaining turns. An exhausted budget renews automatically. Give a positive `N` to start a fresh round of `N` turns. |
| `/goal clear` | Drop the goal entirely. |
| `/goal wait <pid> [reason]` | Park the loop on a background process — it stops re-poking the agent every turn while the process runs, and auto-resumes when it exits. |
| `/goal unwait` | Drop the wait barrier and resume the loop immediately. |
| `/goal gate add <command>` | Add a **quality gate**: a shell command that must pass before the goal can be judged done. See [Quality gates](#quality-gates). |
| `/goal gate add --freeze <path> <command>` | Add a gate and freeze the files it checks, so the agent cannot pass it by editing them. See [Freezing what a gate checks](#freezing-what-a-gate-checks). |
| `/goal gate` or `/goal gate list` | List the goal's gates and their pass/fail state. |
| `/goal gate remove <N>` | Remove the Nth gate (1-based). |
| `/goal gate clear` | Remove all gates. |

The classic CLI, TUI, Desktop, dashboard chat, and messaging gateway use one shared `/goal` command handler. This includes draft/show, inline contracts, wait/unwait, quality gates, and the clear/stop/done aliases. Desktop goal controls use the same handler, too. ACP does not currently advertise or implement `/goal`.

On Desktop, expand the goal card to copy the full goal text. Use the pencil to edit the objective in place. Saving changes the next continuation, not the turn already running. The turn count, completion criteria and quality gates stay intact. Editing a paused goal leaves it paused. Pause, resume and stop are available directly in the card header.

If the connection drops while **Edit goal** or **Add criterion** is open, the dialog stays open with your text, caret and selection, and you can keep typing. **Save** / **Add** wait with "Updates and sending paused" until the chat's machine is back and has reloaded the goal. Nothing is sent on its own; you click Save when it is offered. If the goal was changed or replaced in the meantime, the dialog says so and the change is refused instead of being applied to the other goal. Cancel discards the text. An open dialog belongs to one chat on one machine and profile, so it never appears in another chat, even one with the same goal text.

On Desktop, a finished goal's card gets a **✕ Dismiss goal** button right away. So does a goal that has had no turn for 6 hours while nothing is running and it is not waiting on a timer, process, or session; its card also shows how long it has been idle (`Goal paused · Turn 3/250 · idle 2d`). Dismissing is the same as `/goal clear`, without the "this cannot be undone" confirmation a live goal asks for.

`/goal draft <text>` both creates the goal and starts its first turn, including when drafting is unavailable and Hermes falls back to a free-form goal. `draft` is a whole-word subcommand: `/goal drafting docs` keeps `drafting docs` as the literal objective without calling the draft model.

Messaging platforms retain their access rules: `/goal gate add` requires an explicitly configured gateway admin; listing, removing, and clearing gates remain available for recovery. Rendering and turn scheduling are surface-specific, but command parsing and persisted goal changes are shared.

## Completion contracts

A bare `/goal <text>` works fine, but a *vague* goal makes for vague judging — the judge can only check what you told it to want. Codex's `/goal` guidance makes the same point: a durable objective works best when it names **what done means, how to prove it, what not to break, what's in scope, and when to stop**. Hermes adapts this as an optional **completion contract** layered on top of the existing goal loop.

A contract has five fields, all optional:

| Field | Meaning |
|---|---|
| `outcome` | The single end state that must be true when done. |
| `verification` | The specific test / command / artifact that *proves* the outcome. |
| `constraints` | What must not change or regress. |
| `boundaries` | Which files, dirs, tools, or systems are in scope. |
| `stop_when` | The condition under which Hermes should stop and ask for input. |

When a contract is set, both prompts change: the **continuation prompt** tells the agent to target the verification surface and respect the constraints, and the **judge prompt** decides `done` *only when the verification criterion is met with concrete evidence* (a command result, file excerpt, test output) — not a loose "looks done" claim. This directly tightens the most common `/goal` failure mode (premature completion or endless over-continuation on an underspecified objective).

### Two ways to set a contract

**1. Let Hermes draft it** (recommended — adapted from Codex's "let the agent draft the goal" tip):

```
/goal draft Migrate the auth service from session cookies to JWT
```

Hermes expands your one-liner into a full contract via the `goal_judge` auxiliary model, sets it, and shows you the result so you can review or tighten any field. If the aux model is unavailable, it falls back to a plain free-form goal — drafting never blocks setting a goal.

**2. Write it inline** with `field: value` lines:

```
/goal Migrate auth to JWT
verify: pytest tests/auth passes
constraints: keep the /login response shape unchanged
boundaries: only touch services/auth and its tests
stop when: a DB schema migration is required
```

The first non-field line(s) are the goal headline; recognized field prefixes (`verify:`, `verified by:`, `constraints:`, `preserve:`, `boundaries:`, `scope:`, `stop when:`, `blocked:`, …) populate the contract. A plain goal with an incidental colon (`Fix bug: the parser drops commas`) is **not** mangled — only known field prefixes are pulled out.

Use `/goal show` to review the active contract. Contracts persist in the session store's `state_meta` alongside the goal, so they survive `/resume`. Old goals from before this feature load unchanged (no contract). Contracts and `/goal add` criteria compose: subgoals fold into the contract as extra criteria the judge must also satisfy.

## Adding criteria mid-goal: `/goal add`

While a goal is active you can append extra acceptance criteria with `/goal add <text>` without resetting the loop. Each call adds one numbered item to the goal's subgoal list; the **continuation prompt** the agent sees on the next turn includes the original goal plus an "Additional criteria the user added mid-loop" block, and the **judge prompt** is rewritten so the verdict must consider every subgoal — the goal isn't marked done until the original objective **and** every subgoal are met.

| Command | What it does |
|---|---|
| `/goal add <text>` | Append a new criterion to the active goal. Requires an active `/goal`. |
| `/goal subgoals` | Show the current numbered subgoal list. |
| `/goal remove <N>` | Remove the Nth subgoal (1-based). |
| `/goal remove all` | Drop every subgoal but keep the original goal intact. |

Subgoals are persisted alongside the goal in the session store's `state_meta`, so they survive `/resume`. Setting a new `/goal <text>` replaces the goal and clears the subgoal list; `/goal clear` does the same.

Use this when you start a loop ("fix the failing tests") and notice partway through that you also want it to "and add a regression test for the bug you just patched" — `/goal add a regression test` tightens the success criteria without breaking the running loop.

## Quality gates

A completion contract makes the judge stricter, but the judge is still an LLM reading prose. A **quality gate** is stronger: a deterministic shell command that must exit 0 before the goal can complete at all. Inspired by Prime-Agent's bounded autonomous mode (`--autonomous-gate`).

```
/goal Fix the flaky session tests
/goal gate add scripts/run_tests.sh tests/hermes_cli/test_goals.py
```

How it works, each turn:

1. **Gates run before the judge.** If any gate fails, the judge is *not called* — a red gate is deterministic evidence the goal isn't done. The gate's exit code and output tail (last ~3 KB) become the continuation prompt, so the agent iterates against the actual failure instead of a vibe.
2. **All gates pass → normal judging.** The LLM judge then decides whether the work is complete, needs more work, must wait, or is blocked.
3. **Every boundary re-runs a failed gate.** The command executes against the current inputs each time; a stale result is never replayed, so a gate whose input you just repaired passes on the next boundary. The retry cap bounds a genuinely stuck red suite.
4. **Retries are bounded.** Each gate defaults to 3 retries and a 5-minute timeout. When a gate exhausts its retries the goal auto-pauses (like the turn budget) with a message telling you to fix it manually, remove the gate, or `/goal resume`.

Gates persist with the goal in the session store's `state_meta` (they survive `/resume` and context compression), and gate management (`/goal gate …`) is safe mid-run on the gateway — gates only run at turn boundary.

Gates and contracts compose: use a contract to shape *what the agent aims for*, and gates to make *"done" mechanically checkable*. When both are set, gates run first.

### Freezing what a gate checks

A gate proves the goal is done only if the agent can't change the check itself. Without a freeze, an agent stuck on a failing test can edit the test until it passes (an assert weakened, the expectation rewritten to match the bug, a `conftest.py` that skips the file), and the gate goes green.

`--freeze <path>` hashes the named files or directories when you add the gate:

```
/goal gate add --freeze tests/test_auth.py --freeze tests/fixtures scripts/run_tests.sh tests/test_auth.py
/goal gate add --freeze tests,conftest.py pytest tests
```

At each turn boundary the gate first re-hashes its frozen paths. If any byte changed, or a file was added, removed or renamed under a frozen directory, the gate fails *without running*. The agent is told which paths changed and asked to restore them, and the attempt counts toward the gate's retries like any other failure. Once the files match again, the gate runs normally.

- Paths are relative to the directory the gate runs in; quote one that contains spaces (`--freeze "my tests"`). When you add the gate, these are refused: a missing path, a directory with more than 10,000 entries, a directory containing a symlink (its target could change without the snapshot noticing; freeze the target instead), and a directory containing a repository (`.git` hooks and config run code but change on every commit; freeze the test files, not the repo root).
- Only the cache directories a check regenerates on each run (`__pycache__`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache`) are left out of the snapshot, so a passing run never counts as tampering. Everything else is included, a stray `.pyc` too. A frozen gate runs with a fresh private Python bytecode cache (`PYTHONPYCACHEPREFIX`), so bytecode the agent leaves in those directories is never loaded in place of the frozen source.
- The frozen paths are checked again after the command finishes, and a pass is discarded if one is still changed. A process that swaps a file in and restores it before the command exits is not caught. The freeze stops an agent from taking the shortcut of editing its check; it is not a sandbox against an agent racing the gate on purpose.
- Freeze every input the check reads that must not change: configuration such as a root `conftest.py`, `pytest.ini` or a runner script counts too.
- Freezing is opt-in per gate. A goal that legitimately adds tests should freeze only the files that must not change.
- To change a frozen file on purpose, `/goal gate remove` the gate and add it again. This takes a new snapshot.
- `/goal gate list` shows each gate's frozen paths. Freezes persist with the gate across `/resume` and context compression.

## When the goal continues

Hermes checks whether to continue after a turn ends, not on a repeating timer. At most one automatic continuation can be waiting for the current goal. A long turn doesn't build up a backlog of reminders.

While subagents from this session are working, Hermes lets them finish instead of sending another automatic reminder. You can still send messages, and completed results still reach the parent. Subagents in other sessions don't hold up this goal.

### Idle wakes: what resumes a parked or quiet goal in a messaging gateway

Process exits and returned subagent results deliver their own turns, which resume the goal. Two cases have no such event, so the gateway polls for them every 15 seconds and, if the session is idle, starts the goal's next turn itself:

- **A timed park whose deadline passed** (`wait_for_seconds`). The goal resumes with its normal continuation prompt.
- **Background work still running after the check-in interval** (a pid/session park): a check-in that names what the goal is waiting on and asks the agent to read its output, keep waiting if healthy, or fix/stop it if stuck (Claude Code's background-work check-in). Counted against the check-in cap below.
- **A quiet active goal** (not parked, no continuation queued, e.g. after a judge error or a lost queue entry). The gateway sends a check-in after `goals.checkin_minutes` (30), then after 2x and 4x that interval, at most `goals.max_idle_checkins` (3) times between real events. A real event is any turn the goal loop did not start: a message from you, or a worker/process result. This mirrors Claude Code's `/goal` check-ins (30 min, doubling to 2 h, 3 idle check-ins).

A goal can carry its own interval (`GoalManager.set_checkin_minutes(n)`; `0` = off for that goal), which overrides `goals.checkin_minutes`. Goals idle for more than 6 hours are never woken; a timed park counts from its deadline, so a longer one still wakes. Set `goals.checkin_minutes: 0` to turn idle wakes off; a due goal status, the dated step of a `wait_on_owner` and, with the pre-turn probe below on, a parked goal still wake. While Hermes is paused (`hermes pause`) no goal is woken; a wake that came due starts after `hermes resume`, however long the pause. A continuation already queued when the pause lands is kept with the goal and starts after the resume too, also with `goals.checkin_minutes: 0` and in a Desktop or TUI chat; a `/goal pause`, `/goal resume`, new goal or newer continuation replaces it. A goal in a direct message is not woken while its sender is no longer on the allowlist (not checked when access is given by role). The classic CLI has its own idle hook for parked goals.

### Look before a turn: the pre-turn probe (gateway)

A goal that only waits (workers running, a build in progress) still gets turns: a continuation after an event, the continuation of an expired park, a check-in. Each reads the whole conversation again to find nothing. `goals.pre_turn_probe` lets the gateway run a script of yours first and start the turn only when there is something to do. It is off by default (`goals.pre_turn_probe.mode: off`), and never asked for a Desktop or TUI chat, where the gateway's idle scan starts no goal turns.

The gateway runs `goals.pre_turn_probe.command` with the session id as its last argument, under the session's profile. The script prints one JSON line (the last line of its output counts) and exits 0:

```json
{"verdict": "nothing", "items": [], "out": ["t_1234", "nightly build"]}
```

| Verdict | What happens |
|---|---|
| `work` | The turn starts as usual, with `items` listed in its prompt. |
| `nothing` | No turn starts. The goal parks; `out` names what it waits for. |
| `unknown`, a non-zero exit, no answer within `goals.pre_turn_probe.timeout_s` (60), or output that is not the JSON line | The turn starts as if there were no probe. |

It is asked in three places: before a continuation is queued after a turn (after the judge and the holds below), when a timed park runs out, and when an idle check-in is due. Goal status turns, blocker checks, quality-gate retries, failed-turn retries and anything a person or an event starts are never held back.

**The quiet schedule.** While the answer is `nothing`, the goal's next turn is the next entry of `goals.pre_turn_probe.quiet_schedule_minutes`: 30, 30, 58 and 58 minutes. After those it gets one turn every `goals.pre_turn_probe.max_wait_minutes` (120), which also caps each entry. These turns start whatever the probe says (it is still asked, so `work` items are in the prompt), and a silent one counts against `max_turns`, also when it parked the goal again. An empty list leaves only the maximum wait. A park you or the agent set that runs out with nothing to do waits for the same next turn; one that names its events (`wait_on_events`) ends at its own maximum wait, which always starts the turn. Real work starts the schedule over: an event whose turn replied, a `work` answer with new items, or a turn that changed something and replied, also when it parked the goal again. The entries are 58 and not 60 because providers keep a prompt cache for one hour.

**Waking up.** A message, a worker result or a finished job ends the probe's park: its own turn runs, and the goal is judged again. A waiting goal is also probed every `goals.pre_turn_probe.recheck_minutes` (10), and new `work` starts a turn. Items the agent already had a turn for don't wake it again until the next scheduled turn, in whatever order the probe lists them and whatever age they show (`2.0 h`, `80 min`). If that turn says nothing, the wait goes on to its old deadline. The rechecks and the end of a wait do not depend on the idle check-ins: they also run with `goals.checkin_minutes: 0`.

**Trying it out.** `mode: shadow` runs the probe in the three places and only logs the answer; nothing else changes. Each answer is one line in `gateway.log`, where `place` is 1 (after a turn), 2 (expired park), 3 (check-in) or `recheck`:

```
goal probe <session id> place=1 verdict=nothing items=0 ms=840 acted=no
```

`goals.pre_turn_probe.sessions` limits it to the listed session ids (empty = every goal). Changes apply at the next use, without a restart. After a switch to `off`, a goal the probe had parked still wakes at its next scheduled turn or event. One goal can carry its own `mode`, `max_wait_minutes` and `recheck_minutes` (`GoalManager.set_pre_turn_probe(...)`; no arguments = back to the config) and its own schedule (`GoalManager.set_quiet_schedule([45, 58])`; with `repeats=True` the last entry recurs instead of the maximum wait), but it cannot turn on what the config has off.

### Goal status floor

`GoalManager.set_report_minutes(n)` makes sure you get a goal status at least every `n` minutes (`0` = off, the default). A goal status is a reply with a line that opens with `⊙ goal status`; one in the final response of any turn that completed starts the interval again. Delivery is not checked: a status whose send was muted or failed starts it again too, so you can go one extra interval without one. When there was none for the whole interval, the next queued continuation asks for one; an idle session gets a turn of its own for it, which the goal judge does not read, also while the goal is parked or its check-ins are spent. That turn does not lift the park and does not count as a check-in. `quiet_reports()` stops the asking until the next real event (the event whose own turn made the call does not count). A paused goal does not ask. The classic CLI only sees the line on continuations: its idle hook starts no status turn.

### Quiet check-ins

Two calls let an agent space these out. `note_report_read(changed)` records what the read behind a status found: each unchanged read doubles the interval (at most 480 minutes), a change or a real event sets it back. `wait_on_owner(items, next_dated_at)` is for a goal whose every open item waits on you, an outside party or a date: it asks for one status that lists `items`, then starts no status, check-in or park-expiry turn until a real event or `next_dated_at`. A file `state/goal-adaptive-wakes.off` under the Hermes root turns both off, also for goals already waiting.

Between statuses, a check-in or an expired timed park that finds nothing new posts nothing: its prompt tells the agent to reply with only `NO_REPLY`, which is not delivered. After a silent expired park the same wait starts again and one goal turn is counted, so `max_turns` still ends an endless wait.

### Continuations follow changes, not turns (gateway)

After a turn the user did not author (a kanban wake, a page, a worker result), the gateway queues the next continuation only if that turn had a side effect: at least one write-class tool call (a kanban create/comment/complete/block, a file write, a `git commit`/`push`, a `gh` mutation, a cron change, an unknown tool or shell command). A turn whose tool calls were all reads (`kanban_show`, `read_file`, `git status`, `gh pr view`, a `gh api` GET) or that made none (a NO_REPLY) still gets the judge's done/blocked/wait/budget verdicts, but no continuation; the idle check-in above is the next nudge, and the turn does not count against `max_turns`. A message from you always continues, and so does the goal's own continuation or check-in turn (the hold is for wakes and pages, not the loop's heartbeat). A held turn is never the last word: when no idle check-in can follow it (`checkin_minutes` 0 in config or on the goal, or the check-in budget spent), the continuation is queued anyway and the gateway log says `held: read-only turn, no check-in configured`. A turn during which the session was compacted counts as unknown and always continues, because the compacted transcript no longer shows where the turn began. The table lives in `hermes_cli/goal_turn_effects.py::TOOL_EFFECTS`; `goals.nudge_on_read_only_turns: true` restores a continuation after every judged-continue turn.

A continuation the goal queued itself does not queue the next one: the next goal turn comes from your message, a completion event (a delegation batch, a background job, a kanban handback) or the idle check-in, and the gateway log says `goal continuation held for <session> (self_chain)`. This holds even when no idle check-in can follow (check-ins off, or the check-in budget spent): the goal stays active and waits for your message or a completion event, which also re-arms the check-ins, and the log says `(next nudge: a real event or a message)`. `goals.self_chain: true` restores the old chaining.

### Failed turns pause the goal (gateway)

When a gateway turn raises before the agent can answer (for example the model client cannot be built because a provider SDK is missing), the judge never sees the error notice. The goal pauses with reason `turn failed (<ErrorType>); fix the error, then /goal resume` and a `⏸ Goal paused — this turn failed …` notice follows the usual error reply. No synthetic continuation is queued, so a deterministic failure cannot turn into a stream of error messages. The pause is durable: fix the error, then `/goal resume` (or just send a message to retry the turn by hand).

### No-progress stop

If `goals.no_progress_turns` (4) judged-continue turns in a row make no tool call (the agent is only answering the judge), the goal pauses with a `⏸ Goal paused — … without doing anything` notice. `/goal resume` continues it; `0` disables the check.

**Background terminal processes don't count as active agents.** For example, starting a CI watcher doesn't pause the goal, even if the watcher stays open indefinitely. Its notifications still arrive normally. To explicitly wait for a particular local process, use `/goal wait <pid> [reason]`. Use `/goal unwait` to lift that wait early.

Parking a goal on a process marks it `completion_required`, so its completion turn is delivered even in messaging gateways where `display.background_process_agent_notify` (default `off`) suppresses other background exit turns.

## Behavior details

### The judge

After every turn, Hermes calls an auxiliary model with:

- The standing goal text
- The latest final response (the beginning and end for reports over 4,000 characters)
- Earlier results for checklist items, including short quotes from the reports that established them
- A system prompt telling the judge to reply with strict one-line JSON: `{"verdict": "done" | "blocked" | "needs_user" | "needs_external" | "continue" | "wait", "reason": "<one-sentence rationale>"}` (wait verdicts add `wait_on_session` / `wait_on_pid` / `wait_for_seconds`; the legacy `{"done": <bool>, "reason": "..."}` shape is still accepted)

For a multi-part objective, the first successful evaluation can extract a checklist directly from your goal. Open the goal card or run `/goal subgoals` to inspect it. A ✓ means the judge found supporting evidence in an agent report, not that Hermes independently verified the result. A later failure can reopen an item. You can add or remove criteria; clearing the checklist prevents automatic recreation for this goal. Replacing the goal starts fresh.

For example, if the first report confirms the PRs were opened and the next confirms the last recordings were attached, the judge can finish without asking for the PR count again. The original goal, manual criteria, completion contract and quality gates still apply. When the agent can't go on, the judge says why, and the goal **pauses** instead of burning budget or being waved through as complete:

- **`needs_user`** — a decision, permission, or input is missing. Only a reply submitted after the request can be evaluated as an answer. If a previous version did not record when it paused, use `/goal resume`. If your reply is too long to evaluate intact, Hermes stays paused and asks for a short answer. Background notifications, earlier messages, and the assistant saying you approved something do not count. If the judge determines your answer resolves the blocker, the goal resumes with its remaining budget. You can also use `/goal resume` directly.
- **`needs_external`** — the only blocker is independently observable, such as whether a file is available. The classic CLI can run read-only checks after roughly 2, 5 and 10 minutes. These checks consume turns and can verify the external condition, not give permission. Desktop, TUI and messaging check your replies instead. After three unsuccessful counted checks the goal holds until `/goal resume`.
- **`blocked`** — the goal is **unachievable** as stated (impossible, out of scope). It pauses with `🚫 Goal judged unachievable — paused` and stays paused until you `/goal resume` or replace it with `/goal <text>`: replying never restarts it.

Pausing with `/goal pause` (or Ctrl+C) also holds until `/goal resume`. In Desktop, steering or redirecting a running goal pauses automatic continuation. The current turn can still respond to your message. Stop, Escape and `/stop` also pause the goal when you interrupt a running turn in an updated Desktop and gateway. A queued message left for later is not a steer. Using Send now to advance the queue does not pause the goal.

### Fail-open semantics

If the judge errors (network blip, malformed response, unavailable aux client), Hermes treats the verdict as `continue` — a broken judge never wedges progress. The **turn budget** is the real backstop.

### Turn budget

Default is 20 continuation turns (`goals.max_turns` in `config.yaml`). When the budget is hit, Hermes auto-pauses and tells you exactly how to proceed:

```
⏸ Goal paused — 20/20 turns used. Use /goal resume to keep going, or /goal clear to stop.
```

If you pause at 8/12, `/goal resume` keeps you at 8/12 with four turns left. At 12/12, resuming gives you another 12 turns. `/goal resume 5` explicitly starts a new five-turn round.

### User messages always preempt

Any real message you send while a goal is active takes priority over the continuation loop. On the CLI your message lands in `_pending_input` ahead of the queued continuation; on the gateway it goes through the adapter FIFO the same way. The judge runs again after your turn — so if your message happens to complete the goal, the judge will catch it and stop.

### Mid-run safety (gateway)

While an agent is already running, `/goal status`, `/goal pause`, `/goal clear`, `/goal wait`, and `/goal unwait` are safe to run — they only touch control-plane state and don't interrupt the current turn. Setting a **new** goal mid-run (`/goal <new text>`) is rejected with a message telling you to `/stop` first, so the old continuation can't race the new one.

### Continuation replies do not quote the goal message (gateway)

A continuation prompt is not a reply to the message that set the goal, so on platforms that quote a reply target (Telegram) its progress bubbles and final reply are posted to the chat/topic without quoting that original message. Only your own messages are answered as replies.

### Persistence

Goal state lives in the session store's `state_meta` keyed by `goal:<session_id>`. That means `/resume` picks up right where you left off — set a goal, close your laptop, come back tomorrow, `/resume`, and the goal is still standing exactly as you left it (active, paused, or done).

### Prompt cache

The continuation prompt is a plain user-role message appended to history. It does **not** mutate the system prompt, swap toolsets, or touch the conversation in any way that invalidates Hermes' prompt cache. Running a 20-turn goal costs the same cache-wise as 20 turns of normal conversation.

## Configuration

Add to `~/.hermes/config.yaml`:

```yaml
goals:
  # Max continuation turns before Hermes auto-pauses and asks you to
  # /goal resume. Default 20. Lower this if you want tighter loops;
  # raise it for long-running refactors.
  max_turns: 20
  # Idle wakes for a quiet goal: first check-in after N minutes, then 2x, 4x.
  # 0 turns ordinary idle wakes (and timed-park resumes) off in the gateway.
  # Incomplete-turn retry timers still wake at their deadline.
  checkin_minutes: 30
  # Check-ins between real events (a user message or a worker/process result).
  max_idle_checkins: 3
  # Pause after this many judged-continue turns in a row with no tool call (0 = off).
  no_progress_turns: 4
  # Gateway: park after consecutive incomplete agent turns (minimum 1).
  # Retry after 60s, then double up to 30 min; one notice per failure streak.
  # A completed turn or human message resets the streak, not unrelated wait barriers.
  # Failed turns skip gates/judging; resumable iteration-limit handoffs still count.
  max_incomplete_turns: 3
  # true = queue a continuation even after a read-only / no-tool turn nobody asked for.
  nudge_on_read_only_turns: false
  # true = a continuation the goal queued itself may queue the next one (old behaviour).
  self_chain: false
  # Gateway: true = post the routine "↻ Continuing toward goal" line in chat.
  # Default false: chat sees pauses, parks and completions.
  announce_continuations: false
  # Gateway: run a script before the loop starts a turn of its own; see "Look before a turn".
  pre_turn_probe:
    mode: off            # off | shadow (log only) | on
    sessions: []         # only these session ids; empty = every goal
    command: ""          # run with the session id appended, e.g. "python3 ~/bin/goal-probe.py"
    timeout_s: 60
    max_wait_minutes: 120
    recheck_minutes: 10
    quiet_schedule_minutes: [30, 30, 58, 58]
```

### Choosing the judge model

The judge uses the `goal_judge` auxiliary task. By default it resolves to your main model (see [Auxiliary Models](../configuration.mdx#auxiliary-models)). If you want to route the judge to a cheap fast model to keep costs down, add an override:

```yaml
auxiliary:
  goal_judge:
    provider: openrouter
    model: google/gemini-3-flash-preview
```

The judge call is small (~200 output tokens) and runs once per turn, so a cheap fast model is usually the right call.

## Example walkthrough

```
You: /goal Create four files ~/.hermes/cache/scratch/note_{1..4}.txt, one per turn, each containing its number as text

  ⊙ Goal set (20-turn budget): Create four files ~/.hermes/cache/scratch/note_{1..4}.txt, one per turn, each containing its number as text

Hermes: Creating ~/.hermes/cache/scratch/note_1.txt now.
  💻 echo "1" > ~/.hermes/cache/scratch/note_1.txt   (0.1s)
  I've created ~/.hermes/cache/scratch/note_1.txt with the content "1". I'll continue with the remaining files on the next turn as you specified.

  ↻ Continuing toward goal (1/20): Only 1 of 4 files has been created; 3 files remain.

Hermes: [Continuing toward your standing goal]
  💻 echo "2" > ~/.hermes/cache/scratch/note_2.txt   (0.1s)
  Created ~/.hermes/cache/scratch/note_2.txt. Two more to go.

  ↻ Continuing toward goal (2/20): 2 of 4 files created; 2 remain.

Hermes: [Continuing toward your standing goal]
  💻 echo "3" > ~/.hermes/cache/scratch/note_3.txt   (0.1s)
  Created ~/.hermes/cache/scratch/note_3.txt.

  ↻ Continuing toward goal (3/20): 3 of 4 files created; 1 remains.

Hermes: [Continuing toward your standing goal]
  💻 echo "4" > ~/.hermes/cache/scratch/note_4.txt   (0.1s)
  All four files have been created: ~/.hermes/cache/scratch/note_1.txt through ~/.hermes/cache/scratch/note_4.txt, each containing its number.

  ✓ Goal achieved: All four files were created with the specified content, completing the goal.

You: _
```

Four turns, one `/goal` invocation, zero "keep going" prompts from you.

## When the judge gets it wrong

No judge is perfect. Two failure modes to watch for:

**False negative — judge says continue when the goal is actually done.** The turn budget catches this. You'll see `⏸ Goal paused` and can `/goal clear` or just send a new message.

**False positive — judge says done when work remains.** You'll see `✓ Goal achieved` but you know better. Send a follow-up message to continue, or re-set the goal more precisely: `/goal <more specific text>`. The judge's system prompt is deliberately conservative to make false positives rarer than false negatives.

If you find a judge verdict unconvincing, the reason text in the `↻ Continuing toward goal` or `✓ Goal achieved` line tells you exactly what the judge saw. That's usually enough to diagnose whether the goal text was ambiguous or the model's response was.

## Attribution

`/goal` is Hermes' take on the **Ralph loop** pattern. The user-facing design — keep a goal alive across turns, don't stop until it's achieved, with create/pause/resume/clear controls — was popularised and shipped in [Codex CLI 0.128.0](https://github.com/openai/codex) by Eric Traut on OpenAI's Codex team. Our implementation is independent (central `CommandDef` registry, session-store `state_meta` persistence, auxiliary-client judge, adapter-FIFO continuation on the gateway side) but the idea is theirs. Credit where credit's due.
