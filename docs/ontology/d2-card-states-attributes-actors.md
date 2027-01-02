# Ontology D2: card states, waits, attributes and actors

Card t_72b137d0. Design only: nothing here is built. Read at hermes-agent `fe3fafbf4cc` (VA) and hermes-home
`6faed6dee38` (VH), 2026-12-23. Unprefixed file names are under VA `hermes_cli/`; `vh:` means VH `scripts/`.
Sibling notes: D1 (PRs, reviews, holds, rulings), D3 (runs, homes, wakes), D4 (landing), D5 (deployment), D6 (hosts).

Board numbers are from a read-only read of the live default board on 2026-12-23. "7 days" means the last 7 days.
Older event counts are too low, because `vh:kanban-events-retention.py` prunes events, some of them 24 hours after a
card is done.

## 1. Summary

The five faults need three new records and one new file:

| Record | Answers | Replaces |
|---|---|---|
| `task_waits` table | what is this card waiting for, who must act, what releases it | reason text, `unblock_when:` parsing, event replay, `_review-hold` as an assignee |
| `task_attrs` table | what kind of work, which repos and files, where it may run | body-line parsers and body rewrites |
| actor columns on comments, plus `config/actors.json` | who wrote this, person or machine, was it proven | more than 20 name lists in two repos |
| `card_landing()`, a computed answer over D1's PR rows, and a `close_kind` column | did the work land | `done` plus text searches |

Review turn needs no record of its own. It is the open wait on a card in `review`.

The carve has 34 slices. `kanban_db.py` (25,503 lines) is the bottleneck: five slices edit it, strictly one after
another, and D1 and D3 will want it too. The skeleton slice adds every hook point in one PR so that the other
slices can work in their own files.

## 2. Premise check

I searched all 47 boards and the open PRs of both repos. No card or PR owns any of the five faults. The nearest work:

| Item | State | Effect here |
|---|---|---|
| VA#1272 (t_bdf4340d) | open draft | deletes retired mint-cap names in `kanban_db.py`; must land before S01 |
| t_50251747 | minted 12-23 | "two pin regexes that disagree": the same regexes as fault 4; its fix lands first and P2 then replaces both |
| VA#1267 | merged while I wrote this | adds status `backlog` to the Linear sync; no conflict, but S01 must know the status |
| VH#19616 (t_0bec38ac) | open | edits `fleet-pause`; must land before W8 |

Migrations already on main:

| Migration | State |
|---|---|
| `tasks.no_worker` replaced a body phrase | finished; this is the pattern to copy (column, one backfill, no parser left) |
| `tasks.origin_host`, `workspace_of`, `task_links.kind`, `task_runs.host` | finished |
| `tasks.block_kind` and `next_eligible_at` | half built: a coarse class and a date, no target and no releaser |
| `unblock_when: <kind>:<arg>` (`vh:lib/unblock_when.py`, 10 kinds) | half built: a typed grammar still stored in prose. `task_waits` takes over its kinds |
| `obligations` table (t_df047ff5 and the ownership spec) | live: 8,228 rows, 2,051 of them keyed `blocked:<event id>`. It records who is chasing a decision, not what the card waits for. D3 owns it |
| `task_events.actor_profile`, `actor_session_id` | half built: written on every event, never copied to the comment row |
| Prose no longer pins a card to the Studio (t_c82eded0, `prose_pins_advisory`, default on) | finished for the word lists; one hard prose rule is left (section 6) |
| `tasks.workflow_template_id`, `current_step_key`, `task_runs.step_key` | abandoned: 0 rows of 43,340 cards use them. Do not build on them |

No fault is fully fixed on main. Parts of faults 3 and 4 are dropped (section 9).

## 3. Fault 1: what a card waits for

### What I measured

- In 7 days 473 cards were blocked and **899 cards were parked as `scheduled`**. The audit looked only at `blocked`.
- 1,300 of the 1,736 `scheduled` events have no kind. Their reasons name jobs (434), PRs (348), cards (324) and people
  (518). A date stands in for the real condition. 174 cards were parked three or more times.
- 222 `scheduled` reasons carry a predicate. **111 of them say `time:`, which is not one of the 10 kinds**, so nothing
  ever evaluates it. The card wakes only on its date.
- Of 627 `blocked` events, 104 are creation holds, 447 `needs_input`, 48 `transient`, 26 `capability`.
- Of the 27 cards blocked when I looked, 20 were creation holds. Nothing in the row says so.

### Record

One row per thing waited for. A card may have several. It is released when none is open.

```sql
CREATE TABLE IF NOT EXISTS task_waits (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         TEXT NOT NULL,
    scope           TEXT NOT NULL,   -- park | review | spawn
    kind            TEXT NOT NULL,   -- closed list below
    target          TEXT,            -- canonical argument of the kind; NULL only where the list allows it
    on_actor        TEXT,            -- actor id that must act; NULL = clears without a person
    release_by      TEXT NOT NULL,   -- auto | operator | opener
    due_at          INTEGER,         -- backstop: the wait is satisfied at this time at the latest
    resume_status   TEXT,            -- ready | review | todo
    reason          TEXT,            -- display only; no code may parse it
    source          TEXT NOT NULL,   -- declared | event | trigger | backfill
    opened_event_id INTEGER,
    opened_run_id   INTEGER,
    opened_by       TEXT,            -- actor id
    opened_at       INTEGER NOT NULL,
    state           TEXT NOT NULL DEFAULT 'open',  -- open | satisfied | released | withdrawn
    closed_at       INTEGER,
    closed_by       TEXT,
    evidence        TEXT
);
CREATE INDEX IF NOT EXISTS idx_waits_open ON task_waits(task_id) WHERE state = 'open';
CREATE INDEX IF NOT EXISTS idx_waits_kind ON task_waits(kind, target) WHERE state = 'open';
```

| kind | target | clears by |
|---|---|---|
| `start_hold` | none | operator, or its parents finishing; a later park on a date or a machine-checked condition replaces it |
| `card_done` | `[board:]t_x` | probe |
| `pr_merged`, `pr_deployed` | `owner/repo#n` | D1 PR row, D5 deployment row |
| `host_up` | host id (D6) | probe |
| `episode_closed`, `router_health`, `event`, `obligation_resolved`, `placement_rule_cleared` | as in `unblock_when.py` | probe |
| `job` | detached run id or delegation id | job end (D3, D7) |
| `time` | none, `due_at` required | clock |
| `ruling` | question id | an answer by `on_actor` |
| `person_step` | short label | `on_actor` or the operator |
| `external` | party name | operator |
| `capability` | capability word | operator |
| `breaker` | failure outcome | operator or a new assignee |
| `host_load` | none | dispatcher load gate |
| `pause` | pause manifest id | the resume of that manifest |
| `verdict`, `checks`, `land`, `live_evidence` | `owner/repo#n` | scope `review` only (section 4) |
| `cooldown`, `overlap`, `pr_owner` | run id, card id, card id | scope `spawn` only |
| `unknown` | none | operator |

**Writer.** `kanban_db_waits.py` alone. It is called from `_append_event`, which every kernel status verb already goes
through. A trigger covers the few direct writers (dashboard, repair, import): a card that enters `blocked` or
`scheduled` with no open wait gets an `unknown` row, and a card that leaves its parked state has its open rows closed.
The trigger never raises.

**Invariant.** A parked card has at least one open wait. `hermes kanban waits --check` lists the cards that break it.

### Readers to convert

| File | Today |
|---|---|
| `kanban_pr_gate.py` | finds the PR, the repo and the deploy condition in reason text |
| `kanban_db.py` | `_latest_block_source`, `_has_sticky_block`, `_ruled_since_block`, `needs_input_page_candidates`, `requeue_host_transient_blocks`, `recompute_ready` |
| `gateway/kanban_owner_wake.py` | `_PRECONDITION_RE` guesses whether a block is a precondition |
| `kanban_overlap.py`, `kanban_db_dispatch.py` | replay events for a hold |
| `kanban_lifecycle_guards.py` | a trigger splits the card body to find `unblock_when: event:` |
| `vh:kanban-unblock-when-sweep.py`, `vh:lib/unblock_when.py` | read the predicate from reason and comments |
| `vh:session-overview.py` | `flip_of` and six regexes |
| `vh:obligation-reconciler.py`, `vh:lib/obligation_holder.py`, `vh:apollo-block-wake.py`, `vh:kanban-stale-blocked-watchdog.py` | `block_kind` plus reason |
| `vh:fleet-pause`, `vh:fleet_pause_lanes/kanban.py` | `"fleet-pause" not in reason` decides who parked the card |
| `vh:kanban-review-merge-pass.py` | `land_ask`, `policy_parked`, `OWNER_HELD` |

### What can be deleted (measured function lines)

| File | Lines |
|---|---|
| `kanban_pr_gate.py`: repo guessing, history test, deploy and owner wording, reason lookup | 574 of 2,085 |
| `kanban_db.py`: the block-source, sticky, ruling and host-text helpers | 136 |
| `kanban_overlap.py` `overlap_hold_until` | 35 |
| `gateway/kanban_owner_wake.py` block classification | 16 |
| `vh:session-overview.py` wait helpers | about 150 |
| `vh:kanban-review-merge-pass.py` ask and park regexes | 71 |

`parse_pr_refs` (79 lines) stays: four other modules use it, and D1 decides its fate.

### Migration order, switch, what stays

1. Table, trigger and hook, switch at `shadow`: rows are written, nobody reads them.
2. Backfill open cards only (495), from the newest block event. A reason that does not parse gets `unknown`, never a guess.
3. Callers can state the wait (`--wait kind:target`, tool field `wait`). Old reasons with `unblock_when:` still parse, once, at write time. `time:<iso>` becomes `time` with `due_at`.
   The two spellings differ on a timed card (`schedule --at`, `block --kind deferred --until`):
   - `--wait kind:target` is an added gate. The card wakes when its time has passed and every `--wait` is closed. Its row
     has source `declared` and survives a new wake time.
   - an `unblock_when:` line in the body or reason is an early exit: the time or the predicate, whichever comes first. Its
     row has source `event` or `backfill` and never holds the timer.

   A park wait can be opened only on a parked card (`blocked`, `scheduled`, `triage`).
   A dispatcher that predates `--wait` (hermes-agent 2304) wakes a timed card at its time and does not see the gate. No text
   can hold it, because text is an early exit. So every process that runs the dispatcher tick must carry this rule before
   `records.waits` goes on.
4. Convert readers one file at a time. Each compares both answers over a copy of the live board before it switches.
5. Delete the parsers.

Switch: `kanban.ontology.waits: off | shadow | on`. `off` drops the trigger and returns every reader to today's path.

Must stay: the operator-authority check on unblock, the home-session guard, the `Need/Why/How to reply` shape check on
human questions, the block-recurrence breaker, and the pr-gate test-isolation checks (`assert_write_allowed`).

## 4. Fault 2: landed, whose turn, and held

### Landed

**What I measured.** 3,206 cards were done in 7 days. 1,864 name a PR in run metadata, 625 declare `no_pr`, and **717
(22%) say neither**.

**Record.** Do not store "landed" on the card: that would be a second copy of the PR's state. Add one column,
`tasks.close_kind`, and compute the rest:

- `close_kind`: `completed | superseded | duplicate | external | abandoned | not_needed`, NULL while open or on old cards.
- `card_landing(conn, task_id)` returns `not_expected | pending | merged | live | abandoned | unknown`, from D1's PR rows
  with role `delivers` and D5's deployment row. No PR row and no declaration is `unknown`, never `merged`.
- `task_links.released_at`, `released_why`: an after-merge edge keeps its kind when it is released. Today
  `release_merged_edges` rewrites the kind to `derived-from`, and `_had_after_merge_release` then searches events to
  learn that a dependency ever existed.

**Writer.** `kanban_card_state.py`, called from the same `_append_event` hook; `kanban_after_merge.py` for the link columns.

**Readers.** `kanban_after_merge.py`, `kanban_open_pr.py` (`find_done_with_open_pr`), `kanban_db.py`
(`_had_after_merge_release`), `vh:session-overview.py` (`receipt`).

**Deletable.** `_had_after_merge_release` (7), `release_prless_closed_parents` (42), and `find_done_with_open_pr` once D1's
rows exist. `_enforce_routed_pr_survivor`, `_enforce_superseded_content` and `_archive_closed_pr_gate` (118 together)
**stay**: they stop work from being lost, whatever the model looks like. They only change where they read the PR from.

### Whose turn

**What I measured.** In 7 days 3,562 review entries went to the assignee `_review-hold` and 2,667 to `human:apollo`. More
than half of all review entries therefore use a made-up assignee to mean "wait for checks". The lifecycle trigger
wrote 308 more with a guessed implementer.

**Record.** An open wait with scope `review`:

| kind | on_actor | meaning |
|---|---|---|
| `checks` | NULL | CI or Prism still running (today `_review-hold`) |
| `verdict` | the reviewer | someone must read it |
| `land` | NULL | approved, the lander has it |
| `pr_merged` | NULL | stacked on another PR |
| `live_evidence` | NULL or an actor | merged, waiting for an observation |

`card_turn(conn, task_id)` returns the oldest open review wait. A send-back closes the review waits.

**Writer.** `kanban_db_waits.py`, from `review_requested`, `changes_requested` and D1's review rows. D4's lander opens `land`
and `live_evidence` through the CLI.

**Readers.** `vh:lib/review_deadman_core.py` (177 lines of inference), `gateway/kanban_watchers.py`,
`kanban_pr_acceptance.py`, `kanban_db.py`.

**Deletable.** `configured_review_hold_assignee`, `is_review_hold_assignee` and `_review_hold_handoff_source` in
`kanban_db.py`, and most of those 177 lines. D1 stops overwriting the assignee when it adds the review row.

### Ready but held

**What I measured.** The respawn guard's own events survive for 6 cards in 7 days, a lower bound because they are pruned
early. Two other causes are far larger:

- `allocation_wait` (no host slot yet): 575 cards.
- An assignee nobody can spawn: 62 cards, nearly all assigned to `apollo`. 20 such cards sit in `ready` now, the oldest from
  2026-12-11. That is fault 5, not a hold.

**Record.** Waits with scope `spawn` for `cooldown`, `overlap` and `pr_owner`. The status stays `ready`. Capacity waits stay
as events: they change every tick and only an explain view reads them.

**Deletable.** Little from this note: about 60 of the 366 lines in `check_respawn_guard`. The open-PR half goes with D1's PR
rows, and the failure-text half needs D3's typed run outcome.

Switches: landing and links use `kanban.ontology.landing`; turn and spawn holds use `kanban.ontology.waits`.

## 5. Fault 3: kind, repo, file scope

### What I measured (12,243 cards in 30 days)

| Line | Cards | Verdict |
|---|---|---|
| `Repo:` | 10,210 (83%) | field. 109 cards carry two or three such lines |
| `## Declared file scope` | 2,030 (17%) | field. Without it, paths found in prose become the scope |
| `kind:` | 1,729 (14%) | field. 42 different spellings |
| "no pr" wording | 1,156 (9%) | field `no_pr`; today a regex on any mention |
| `factory-fallback:` | 754 (6%) | field; `factory_first` is off today, so the mint rule that reads it decides nothing |
| `branch:` 9, `needs:` 3, `browser_class:` 1 | under 0.1% | leave as they are |
| `[milestone]`, `qa:required` | **0** | drop, do not add a field |

### Record

One table serves faults 3 and 4. A row per value, because repos, paths and requirements repeat.

```sql
CREATE TABLE IF NOT EXISTS task_attrs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL,
    name       TEXT NOT NULL,   -- closed list below
    value      TEXT NOT NULL,   -- canonical form, checked by the validator of `name`
    strength   TEXT NOT NULL DEFAULT 'hard',  -- hard | soft
    source     TEXT NOT NULL,   -- flag | body | inherited | skill | reroute | operator | backfill
    reason     TEXT,
    set_by     TEXT,            -- actor id
    set_at     INTEGER NOT NULL,
    removed_at INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_attrs_live ON task_attrs(task_id, name, value) WHERE removed_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_attrs_name ON task_attrs(name, value) WHERE removed_at IS NULL;
```

| name | value |
|---|---|
| `repo` | `owner/name`, lower case |
| `work_kind` | `code`, `fix_round`, `review`, `measure`, `operator`, `host`, `multi_repo`, `research`, `other` |
| `scope_path` | repo-relative path or glob; the single value `any` means unrestricted |
| `no_pr`, `keep_alive`, `publish_ok`, `factory_fallback`, `capability_gap` | the reason text |
| `requires`, `host`, `reach` | section 6 |

A general table has a risk: any name could be written. The list and one validator per name live in `kanban_db_attrs.py`, and
an unknown name is refused.

**Writers.** `kanban_db_attrs.py` alone, on create, on edit, and on re-route. The body is parsed **once, when it is written**.
An edit replaces only the rows with source `body`, so a re-route's row survives a text edit.

**A `repo` row that is not `owner/name`.** `body_repos` keeps a word it cannot resolve (`none`, `the`, a bare name), so a
body row can hold one; a flag cannot. It means "names something we cannot resolve". It counts when a reader asks whether
every repo of the card is in some set, so the answer is no. It never matches a repo, and nothing clones it or shows it as
one. `kanban_db_attrs.is_repo` tells them apart, and the backfill's dry run counts them.

**Precondition of every reader slice.** Code from before hermes-agent 2219 leaves a card it creates with no rows and a
card it edits with stale rows, and a reader cannot tell. A row has a time, but a body has none and
`edited` events are pruned, so there is no fallback to the text. Before `records.attrs` or `records.placement` goes to `on`, and before a later slice that reads rows ships:

1. Every gateway and every CLI that writes the board runs code with hermes-agent 2552. Code with only 2219 writes rows,
   but it reads a `no_pr:` line in an example as a declaration and can miss a scope below a list. The `no_pr` readers
   check a body row against the text for this reason; the `scope_path` readers do not.
2. `python -m hermes_cli.kanban_attr_backfill --db <board> --check` prints `different=0` for each board, in the board
   owner's home.
3. The same check runs again at the cutover. If it differs, `--apply` and check once more.

A card that was closed when the backfill ran gets its rows when it is reopened.

**Readers.** `kanban_db.py` (`body_repos`, `card_declared_scope`, the factory rule), `kanban_branch_base.py`,
`kanban_publish_line.py`, `kanban_mint_scratch.py`, `kanban_retired_repo.py`, `kanban_resources.py`, `kanban_survivor.py`
(`_NO_PR_RE`).

**Deletable.** The parsers move, they do not vanish, while the body is still an input. Real deletions: the milestone helpers
in `kanban_db.py` (16 lines) with `vh:milestone-qa-gate.py`, its rate script, wrapper and test (975 lines) if the owner
agrees (decision O2). The 16 lines go in slice K4.

**Switch.** `kanban.ontology.attrs: off | shadow | on`.

**Must stay.** The scope check on a handback and the retired-repo refusal. They are gates; only their input changes.

## 6. Fault 4: where a card may run

### What I measured

- 7 days: 832 of 3,449 cards carry a `requires:`, `host:` or `reach:` line. 30 days: 2,169, 376 and 365 cards.
- 1,610 of the `requires:` values in 30 days are `none`. Words such as `the`, `and` and `is` were also read as capabilities.
- The system rewrote a body to re-route a card 11 times in 7 days.
- `footprint:` as a line: **0 cards, ever**. The parser is still called for each placement (`kanban_headroom.py:254`).
- Prose: with the live settings the word lists (the `sniff` terms of `host-capabilities.json`) and the skills a text names
  narrow the choice of host (see "has no row" below). So do ssh-shaped host names. `ssh <alias> ... sudo` counts as a
  hard requirement (`ssh_root_hits`, `access_bound_cap`).

### Record

`task_attrs` rows:

| name | value | strength |
|---|---|---|
| `requires` | capability word from `host-capabilities.json`, or `none` | `hard`; no writer stores `soft` |
| `host` | host id (D6), or `any` | `hard` |
| `reach` | host id | `hard` |

**What a card's text or attached skills imply has no row.** `derive()` in `hermes_cli/kanban_host_capabilities.py`
works it out at each dispatcher tick from that tick's capability map and skill index, with or without rows (hermes-agent
3158):

| Source | Strength |
|---|---|
| an attached skill | `hard` |
| `ssh <alias> ... sudo`, for an alias the map lists under `ssh_root` | `hard` |
| a skill the text names | `soft` |
| a `sniff` term in the text | `soft` |

`evaluate()` in the same file then limits the card to the pool hosts that have every enforced capability, soft ones
included. Three things weaken a soft one:

- `host: any` drops it. So does any `requires:` line, `none` included, except for a capability whose tool call ends the run
  on a host without it (`act` in the map, such as `browser-public`).
- If no pool host has the capability, it is normally dropped and recorded as `placement_body_ignored`. One the map marks
  `soft: false`, such as `vps-ssh`, still holds the card.
- A capability in `warn` mode (`mode_of`) only writes an event.

A pin to the Studio with no served `requires` row is refused when it is written. Today it is accepted and dropped later.

**Writers.** Create and edit (sources `flag`, `body`), parents (`inherited`), re-route (`reroute`), and `hermes kanban attr set`
(`operator`). Nothing writes the source `skill`.

**Readers.** The dispatcher passes a `Requirements` value built from rows instead of the body. 19 VA files call one of the parsers
today: `kanban_worker_pool.py`, `kanban_host_capabilities.py`, `kanban_db_dispatch.py`, `kanban_db.py`,
`kanban_create_placement.py`, `kanban_continuation.py`, `kanban_host_affinity.py`, `kanban_pause_hold.py`,
`kanban_placement_block.py`, `kanban_placement_failfast.py`, `kanban_requires_inherit.py`, `kanban_requires_words.py`, the five
`kanban_studio_*` modules, `kanban.py`, `gateway/kanban_gate_tick.py`; in VH `lib/access_bound.py`, `kanban_pool_lint.py`,
`studio-capability-gap.py`. (`kanban_worker_route.py` and `cli_agent_setup_mixin.py` match the audit's grep only through
`card_pinned_provider`, which is about model pins.)

**Deletable.**

| File | Lines |
|---|---|
| `kanban_worker_pool.py`: prose and ssh-text readers | 348 |
| `kanban_worker_pool.py`: pin and reach line parsers, moved to one input parser | 106 |
| `kanban_placement_block.py`, `kanban_placement_failfast.py`, `kanban_studio_pin.py`, `kanban_requires_inherit.py`: code that writes lines into the body | 205 |
| `kanban_studio_pin.py`, `kanban_db_dispatch.py`: prose notices | 50 |
| the footprint call in `kanban_headroom.py`; the parser itself (21 lines in `vh:lib/placement.py`, vendored into VA) goes with D6, which owns that file | 1 |

**Migration order.** Rows in shadow; the dispatcher computes both answers and logs a difference; replay the last 7 days of
cards and explain every difference; switch readers; stop writing the body; delete.

**Switch.** `kanban.ontology.attrs`, plus `kanban.ontology.placement_from: body | rows` for the dispatcher alone. Placement can
go back to the body while the rest stays on rows.

**Switch off (`records.placement`), once typed flags were used.** Flag, re-route and inherited rows have no body line, so the
text must be written first:

1. `hermes kanban dispatch-pause`.
2. `python -m hermes_cli.kanban_attr_backfill --to-body --apply`, run on the board's own home. Without that home's `fleet/`
   files no host or reach row can be written, and each such card prints `not representable; keep dispatch paused`.
3. Its last line must be `different=0`. A row for a reach word the pool no longer names has no text form: remove it
   (`hermes kanban attr rm CARD reach WORD`) and run step 2 again.
4. Set `records.placement` to `shadow` or `off`, run `--to-body` once more (it must report `different=0`), resume dispatch.

A host flag outranks the body's own `host:` line. A create that names two hosts is refused; an edit or `attr set` prints both.

**Must stay.** The Studio default-deny policy and its override record (`kanban_studio_allowlist.py`, `kanban_studio_gap.py`): a
rule, not a workaround, and D6's to restate as a host role. The boot check that the host really has the capability
(`boot_check`). Custody checks before a re-route. When the ssh-and-sudo prose rule goes, the create path must refuse a body
with that shape and no `requires` row. Otherwise a card would run where it has no access.

## 7. Fault 5: actors

### What I measured

- `created_by` is `user` on 3,370 of 3,449 cards in 7 days. The event behind them says profile `default`. The column tells a
  reader nothing.
- One agent, Apollo, is assignee `human:apollo` (7,645 cards in 30 days), `apollo` (176) and `default` (1). The dispatcher treats
  the first as a person and the second as a worker it cannot start.
- Six lists say which comment authors are machines. **No two agree.** `pr-only-ci-reds` (6,202 comments in 30 days) is on one
  list. `sendback-pr-state` (425) is on none. `boomerang-wake` (25,818) is on four.
- 32,701 comments in 30 days are `unverified:default`: scripts that use Apollo's profile without proof.
- Whether a session wrote a comment is stored on its event, not on the comment. **39,881 of 72,685 comments in 7 days (55%)
  have already lost that event** to pruning.
- `vh:machine-identity-registry-lint.py` (120 lines) exists only to keep three of the lists in step after a rename broke them.

### Record

**`config/actors.json` in hermes-home**, one row per actor: `id`, `kind`, `operator` (true or false), `spawnable`, `aliases`,
`assignee_label`.

| kind | examples |
|---|---|
| `person` | `ace`, `dan` |
| `operator_agent` | `apollo` (aliases `default`, `human:apollo`, `user`), `aegis`, `agora` |
| `worker` | `daedalus-opus`, `athena`: from the installed profiles, not listed by hand |
| `automation` | `kanban`, `boomerang-wake`, `pr-only-ci-reds` |
| `external` | `linear:<user id>` |
| `unknown` | everything else |

**Columns on `task_comments`**, set when the comment is written:

- `actor_id`, `actor_kind`.
- `actor_proof`: `token | gateway | run | cron | grant | none`. This is how the kernel already decides `unverified:`.
- `via_child`: 1 when a delegated child wrote it (today the suffix ` (subagent)`).

`tasks` gets `assignee_actor` and `creator_actor`. The label columns stay.

**Writer.** `kanban_actors.py`, called at the comment inserts in `kanban_db.py`. The registry file changes by PR.

**Rule.** Kind and name say who it claims to be. Only `actor_proof` grants authority. A reader that accepts a ruling needs
`operator` true **and** a proof other than `none`, `run` or `cron`.

### Readers to convert

- VA: `kanban_identity.py`, `kanban_worker_policy.py`, `kanban_close_on_guard.py`, `kanban_db.py`, `model_policy.py`,
  `gateway/kanban_owner_wake.py`, `gateway/kanban_boomerang_wake.py`, `gateway/kanban_wake_defer.py`,
  `gateway/kanban_notify_suppress.py`, `tools/kanban_tools.py`.
- VH: 60 files import `our_authors` or `operator_identity`. Those two modules become thin wrappers over the registry, so
  **their importers convert without an edit**. Files with their own lists need an edit: `pr-disposition.py`, `changes_hold.py`,
  `obligation-reconciler.py`, `session-overview.py`, `kanban-cross-session-watch.py`, `lib/machine_card.py`,
  `lib/pr_lifecycle.py`, `lints/minter-signature-lint.py`, `detached-run.py` (D7).

### Deletable

`kanban_db.py` 73 lines, `kanban_db_dispatch.py` 33, `kanban_worker_policy.py` 11, the three VA machine lists and their tests 30,
`our_authors.py` and `operator_identity.py` 85, `machine-identity-registry-lint.py` 120.

### Migration order, switch, what stays

1. Registry file and reader. 2. Columns, written on every new comment. 3. Backfill comments of open cards only. 4. The two VH
wrappers. 5. The remaining readers. 6. Canonical assignee on write: `apollo` and `default` become `human:apollo`, and the 20
stuck cards move to `todo`.

Switch: `kanban.ontology.actors: off | shadow | on`.

**The `unverified:` prefix, the ` (subagent)` suffix and the `[grant:...]` prefix stay in the `author` text for this whole wave.**
45 VH files compare author names. Any one of them missed would read a bare `default` as Apollo and accept a forged ruling. Dropping
the prefix is a later card, after a lint shows no raw author comparison is left.

Also stays: `operator_label_proven`, `worker_ancestor_profile` and `_runs_under_operator_gateway` (84 lines). They are the
trust boundary, and they now fill `actor_proof`.

## 8. Pinned interface (slice S01)

The names below are fixed. A later slice may add a kind or an attribute name, never rename one.

```python
# hermes_cli/kanban_db_waits.py
SCOPES = ("park", "review", "spawn")
STATES = ("open", "satisfied", "released", "withdrawn")
RELEASE_BY = ("auto", "operator", "opener")
KINDS = ("start_hold", "card_done", "pr_merged", "pr_deployed", "host_up", "episode_closed", "router_health", "event",
         "obligation_resolved", "placement_rule_cleared", "job", "time", "ruling", "person_step", "external",
         "capability", "breaker", "host_load", "pause", "verdict", "checks", "land", "live_evidence",
         "cooldown", "overlap", "pr_owner", "unknown")

@dataclass(frozen=True)
class Wait:            # one field per column of task_waits, same names
    ...

class WaitsUnavailable(RuntimeError): ...      # table missing, locked or unreadable
class WaitRefused(ValueError): ...             # unknown kind, or a target that does not fit its kind

def mode() -> str: ...                                          # "off" | "shadow" | "on"; bad config reads "off"
def parse_spec(spec: str) -> tuple[str, str | None]: ...        # "pr_merged:o/r#1"; raises WaitRefused
def open_wait(conn, task_id, *, scope, kind, target=None, on_actor=None, release_by="auto", due_at=None,
              resume_status=None, reason=None, source="declared", event_id=None, run_id=None) -> int: ...
def close_waits(conn, task_id, *, state, closed_by=None, evidence=None, ids=None, scope=None, kind=None) -> int: ...
def open_waits(conn, task_id, *, scope=None) -> tuple[Wait, ...]: ...     # () means none open
def find_open(conn, *, kind=None, scope=None) -> tuple[Wait, ...]: ...
def card_turn(conn, task_id) -> Wait | None: ...
def on_event(conn, task_id, kind, payload, *, event_id, run_id) -> None: ...  # hook in _append_event

# hermes_cli/kanban_db_attrs.py
NAMES = ("repo", "work_kind", "scope_path", "no_pr", "keep_alive", "publish_ok", "factory_fallback",
         "capability_gap", "requires", "host", "reach")
SOURCES = ("flag", "body", "inherited", "skill", "reroute", "operator", "backfill")

@dataclass(frozen=True)
class Attr:            # name, value, strength, source, reason, set_by, set_at
    ...

@dataclass(frozen=True)
class Requirements:    # hard: tuple[str, ...]; soft: tuple[str, ...]; host: str | None; reach: tuple[str, ...];
    ...                # none_declared: bool

class AttrsUnavailable(RuntimeError): ...
class AttrRefused(ValueError): ...

def attrs_from_body(body: str | None) -> tuple[Attr, ...]: ...  # the only body parser; pure
def read_attrs(conn, task_id, *names) -> tuple[Attr, ...]: ...
def requirements(conn, task_id) -> Requirements: ...
def set_attr(conn, task_id, name, value, *, source, strength="hard", reason=None) -> None: ...
def remove_attr(conn, task_id, name, value=None) -> int: ...
def sync_body(conn, task_id, body) -> None: ...                 # hook; replaces rows with source "body" only

# hermes_cli/kanban_actors.py
KINDS = ("person", "operator_agent", "worker", "automation", "external", "unknown")
PROOFS = ("token", "gateway", "run", "cron", "grant", "none")

@dataclass(frozen=True)
class Actor:           # id, kind, operator: bool, spawnable: bool, assignee_label
    ...

def resolve(label: str | None) -> Actor: ...                    # never raises
def may_rule(actor: Actor, proof: str) -> bool: ...             # operator and proof in ("token", "gateway", "grant")
def stamp_comment(conn, comment_id, *, author, run_id, session_ref, grant_id, cron_job, proof) -> None: ...

# hermes_cli/kanban_card_state.py
CLOSE_KINDS = ("completed", "superseded", "duplicate", "external", "abandoned", "not_needed")
LANDINGS = ("not_expected", "pending", "merged", "live", "abandoned", "unknown")

def card_landing(conn, task_id) -> str: ...
def on_event(conn, task_id, kind, payload) -> None: ...         # hook; sets tasks.close_kind
```

hermes-home reads the same tables through one new module, `scripts/lib/card_records.py` (slice R1): `open_waits`, `find_open`,
`card_turn`, `read_attrs` and `card_landing`, with the same names, fields and exceptions, on a read-only connection. No script writes
its own SQL against the new tables, and no script writes to them: writes go through the CLI.

New optional arguments: `create_task(attrs=())`, `block_task(waits=())`, `schedule_task(waits=())`.

**What a failed read returns:**

| Read | On failure | Caller |
|---|---|---|
| `open_waits`, `find_open`, `card_turn` | raises `WaitsUnavailable`, never `()` | `shadow`: use the old path. `on`: hold the card, release nothing |
| `read_attrs`, `requirements` | raises `AttrsUnavailable`, never an empty value | the dispatcher keeps the card waiting with reason `attrs_unreadable` |
| `resolve` with an unreadable registry | a built-in list of `ace`, `apollo`, `aegis`; everything else is `unknown` | no authority is lost or gained, because `may_rule` needs a proof |
| `card_landing` | `unknown` | an after-merge edge stays closed |

**Hook failure.** In `shadow` a hook runs in a savepoint, and an error is logged and rolled back, so the board write still
succeeds. In `on` the error fails the whole write.

**Needed from siblings** (read, not designed here):

- D1: PR rows with `task_id, repo, number, role = delivers, state, merged_at`; review rows with `implementer, reviewer, verdict,
  head_sha, closed_at`; ruling rows that can name a wait (`answers_wait_id`).
- D3: `obligations.wait_id`; a typed run outcome; the kernel hook order in `_append_event`.
- D5: "is this commit live at this path". D6: canonical host id, outage id.

## 9. Where the audit was wrong or out of date

I checked 176 cited sites by file and symbol: all still exist. One site in hermes-skills was not checked. The reports' counted
greps gave the same numbers (13, 27, 42, 69, 20).
What was wrong is weight and meaning:

1. **Milestone status** (lane 1 issue 7): no card used it in 30 days. The last mention is from 2026-11-15. Dropped.
2. **Footprint** (lane 6 issue 1): no card has ever carried the line. Dropped.
3. **Card deadline and `decide_by:`** (lane 8 issue 12): 0 of 12,243 cards. Dropped.
4. **"Guessed from prose"** (lane 2 issue 3, lane 6 issue 1): mostly fixed by t_c82eded0. Only the ssh-and-sudo rule still holds a
   card.
5. **About 2,000 lines of placement parsing** (lane 6 issue 1): I measure 709, plus the 21-line footprint parser. The rest is the
   Studio policy, which stays.
6. **About 1,000 lines for block reasons, mostly `kanban_pr_gate.py`** (lane 1 issue 2): 574 in that file, about 190 elsewhere in VA.
7. **Ready means held for cooldown or an open PR** (lane 1 issue 9): true but small. The two larger causes were missed (section 4).
8. **`blocked` as the place where waits hide** (lanes 1, 3, 9): `scheduled` holds about twice as many cards and was missed.
9. **`Repo:` and `kind:` decide admission at mint** (lane 1 issue 7): that rule is switched off in the live config.
10. **`_enforce_*` and the archive gate as workarounds** (lane 1 issue 6): they protect against lost work and stay.
11. **Lane 2 issue 12 was unsure whether `task_runs` has a host**: it does. 4,953 of last week's 10,891 runs leave it empty. D3.

## 10. Risks

1. **`kanban_db.py` is shared by D1, D2 and D3.** Two waves in it at once will conflict. The operator should give the file one queue
   across the three notes. In this note the order is S01, K1, K2, K3, K4.
2. **A wrong wait releases a card too early, or never.** The reader slices must replay a copy of the live board and explain every
   difference. `unknown` never clears by itself.
3. **Authority leak in the actor change.** One missed reader could accept a script as the operator. This is why the `unverified:` text
   stays and `may_rule` needs proof.

Smaller ones: long-running processes keep old code after a deploy, so the trigger must work for a writer that knows nothing about
waits. The board file is already 608 MB; waits add about 9,000 rows a week, most of them review turns, so W9 prunes closed ones with their card's events.
Boards mirrored to Linear (house-voice today) keep the body as text, and a person's edit there goes through `edit_task`, so
`sync_body` covers it; the new tables are not sent to Linear.

## 11. Decisions for the owner

### O1. Card statuses: keep `blocked` and `scheduled`, or merge them into one "waiting"

- **Problem:** in 7 days 473 cards were blocked and 899 scheduled, often for the same kinds of reason. The two names no longer say
  anything the wait row does not.
- **A. Keep both names; the wait row carries the meaning.** Catch: two words for one state stay visible on the board.
- **B. Merge them into `waiting`.** Catch: 256 hermes-home files name the board database, and each would need a check.
- **C. Keep them stored, show "waiting on X" in every view.** Catch: the views and the raw data use different words.
- **Recommendation: A now, C when session-overview is converted.** The wave does not wait for this answer.

### O2. The milestone QA gate

- **Problem:** your September ruling made Argus review only milestone cards. No card was marked as one in 30 days, and a job still
  checks every 15 minutes.
- **A. Retire the marker, the job and its scripts (975 lines).** Catch: a later milestone review needs a new, small feature.
- **B. Make it a card field.** Catch: a field nobody has used since November.
- **C. Leave it.** Catch: the job and a text search on every review request stay.
- **Recommendation: A.** Only slice F1 waits for this.

### O3. Done cards that say nothing about landing

- **Problem:** 717 of 3,206 done cards in 7 days (22%) name no PR and do not say there is none.
- **A. Refuse `done` until the card says which.** Catch: about 100 refusals a day until every closer learns it, and many of those
  cards are operator or measurement work.
- **B. Accept it, record `unknown`, and show the count weekly.** Catch: a card with lost work can still look finished.
- **C. Refuse only for cards with a `repo` field and work kind `code` or `fix_round`.** Catch: it needs the fields from fault 3 first.
- **Recommendation: B now, C once the fields are live.** The wave does not wait for this answer.

## 12. Not reached

- `complete_task` and `_dispatch_once_locked` end to end; I read the parts these faults touch.
- The dashboard and desktop views of a card, and `kanban_home_index.py`.
- `notify.py` in hermes-skills (lane 9 issue 11 cites it).
- Each of the 45 VH files that compare an author name. Slice C5 starts with that list.
- Boards other than the default one, except for open-card counts. house-voice (302 cards in 30 days) and delegations (395) are the
  only other busy ones.

## 13. Carve table

Tab separated. Tests are new files unless the name exists. VA tests go in `tests/hermes_cli/`, VH tests next to the existing suites.
Each slice also owns its named test file. "D1" to "D7" in the depends column are the first slices of those notes.

```tsv
id	title	repo	owned files	depends on	red on main, green after	size	owner decision
S01	Skeleton: tables, columns, trigger, hooks, switches, four stub modules	hermes-agent	hermes_cli/kanban_db.py; hermes_cli/kanban_db_connect.py; hermes_cli/kanban_lifecycle_guards.py; hermes_cli/kanban_transfer.py; hermes_cli/kanban_db_waits.py; hermes_cli/kanban_db_attrs.py; hermes_cli/kanban_actors.py; hermes_cli/kanban_card_state.py; scripts/kanban_board_access_exceptions.json	-	test_ontology_skeleton.py: a card set to blocked by raw SQL gets one open unknown wait	L	no
W1	Waits: open and close from kernel events, backfill, invariant check	hermes-agent	hermes_cli/kanban_db_waits.py; hermes_cli/kanban_wait_backfill.py	S01	test_waits_from_events.py: a block on pr_merged:o/r#1 opens that kind and target	M	no
P1	Attributes: the one body parser, sync on write, backfill	hermes-agent	hermes_cli/kanban_db_attrs.py; hermes_cli/kanban_attr_backfill.py	S01	test_attrs_from_body.py: a re-route row survives a body edit	M	no
R1	Read library for waits, attributes, turn and landing	hermes-home	scripts/lib/card_records.py	S01	test_card_records.py: a board without the tables raises WaitsUnavailable, not an empty answer	S	no
C1	Actor registry file, reader and lint	hermes-home	config/actors.json; scripts/lib/actors.py; scripts/lints/actor-registry-lint.py	-	test_actors.py: apollo, default and human:apollo resolve to one id	M	no
C2	Actor resolution and comment stamping	hermes-agent	hermes_cli/kanban_actors.py	S01,C1	test_actor_stamp.py: an unproven default comment is stored with proof none	M	no
X1	CLI and tool input: --wait, --requires, --host, --reach, --repo, --kind, --scope; verbs kanban waits and kanban attr; shown in kanban show	hermes-agent	hermes_cli/kanban_parser.py; hermes_cli/kanban.py; tools/kanban_tools.py; hermes_cli/kanban_human_ask.py	W1,P1	test_kanban_typed_input.py: create --requires docker writes a row and leaves the body alone	M	no
P2	Pool and capability code take Requirements instead of a body	hermes-agent	hermes_cli/kanban_worker_pool.py; hermes_cli/kanban_host_capabilities.py	P1	test_requirements_route.py: portable() with a host row and an empty body pins the card	M	no
P3	Dispatcher reads rows; compares both answers in shadow	hermes-agent	hermes_cli/kanban_db_dispatch.py	P2	test_dispatch_from_rows.py: a quoted "host: studio" in prose does not change the route	M	no
P4	Re-route, inherit and Studio-pin code write rows, not body lines	hermes-agent	hermes_cli/kanban_placement_block.py; hermes_cli/kanban_placement_failfast.py; hermes_cli/kanban_requires_inherit.py; hermes_cli/kanban_requires_words.py; hermes_cli/kanban_studio_pin.py; hermes_cli/kanban_create_placement.py	P2	test_reroute_rows.py: a re-routed card's body is byte-identical	M	no
P5	Remaining placement readers	hermes-agent	hermes_cli/kanban_pause_hold.py; hermes_cli/kanban_host_affinity.py; hermes_cli/kanban_continuation.py; hermes_cli/kanban_studio_allowlist.py; hermes_cli/kanban_studio_browser_pin.py; hermes_cli/kanban_studio_capability.py; hermes_cli/kanban_studio_gap.py; gateway/kanban_gate_tick.py	P2	test_placement_readers_rows.py: hard_need answers from a row with an empty body	M	no
P6	Kind, repo, scope and no-PR readers outside kanban_db	hermes-agent	hermes_cli/kanban_branch_base.py; hermes_cli/kanban_publish_line.py; hermes_cli/kanban_mint_scratch.py; hermes_cli/kanban_retired_repo.py; hermes_cli/kanban_resources.py; hermes_cli/kanban_survivor.py	P1	test_attr_readers.py: "there is no PR yet" in prose does not set the no-PR rule	M	no
P7	Placement readers in hermes-home	hermes-home	scripts/lib/access_bound.py; scripts/kanban_pool_lint.py; scripts/studio-capability-gap.py	P1,R1	test_attr_rows_reader.py: a gap is counted from a row with an empty body	S	no
P8	Card minters pass flags instead of body lines	hermes-home	scripts/pager-owner-card.py; scripts/persistence-drift-watch.py; scripts/factory-pr-cards.py; scripts/prism-sendback-stopgap.py	X1	test_minter_flags.py: the argv has --requires and the body has no requires line	S	no
W2	PR gate reads pr_merged and pr_deployed waits	hermes-agent	hermes_cli/kanban_pr_gate.py	W1	test_pr_gate_waits.py: a PR cited as background never releases a card	M	no
W3	Owner wake: block class from the wait, machine comments from the actor	hermes-agent	gateway/kanban_owner_wake.py	W1,C2	test_owner_wake_typed.py: a reason containing "until" with a ruling wait is a ruling	S	no
W4	Predicate sweep reads waits; time: becomes a real kind	hermes-home	scripts/kanban-unblock-when-sweep.py; scripts/lib/unblock_when.py	W1,R1	test_sweep_waits.py: a time wait is released when due	M	no
W5	Session overview: what flips it, landed, author	hermes-home	scripts/session-overview.py	W1,C1,L1,R1	test_overview_waits.py: the group comes from the wait kind, with an empty reason	M	no
W6	Obligation, stale-block and block-wake readers	hermes-home	scripts/obligation-reconciler.py; scripts/lib/obligation_holder.py; scripts/apollo-block-wake.py; scripts/kanban-stale-blocked-watchdog.py	W1,C1,R1	test_block_readers_waits.py: a creation hold is not chased as a decision	M	no
W7	Spawn holds: cooldown, overlap, PR owner	hermes-agent	hermes_cli/kanban_overlap.py; hermes_cli/kanban_db_dispatch.py	W1,P3	test_spawn_holds.py: an overlap hold is an open spawn wait and closes on requeue	S	no
W8	Pause and resume by manifest id	hermes-home	scripts/fleet-pause; scripts/fleet_pause_lanes/kanban.py	X1,R1,D6	test_pause_waits.py: resume leaves an operator's park alone when its reason says fleet-pause	M	no
W9	Retention for closed waits and removed attributes	hermes-home	scripts/kanban-events-retention.py	W1,P1	test_retention_waits.py: closed waits of a card done 11 days ago are pruned, open ones never	S	no
L1	Landing: close_kind, card_landing, link release columns	hermes-agent	hermes_cli/kanban_card_state.py; hermes_cli/kanban_after_merge.py; hermes_cli/kanban_open_pr.py	S01,D1,D5	test_card_landing.py: a released after-merge edge keeps its kind; no PR and no declaration is unknown	M	no
T1	Review turn: checks, verdict, land and live-evidence waits	hermes-agent	hermes_cli/kanban_db_waits.py	W1,D1	test_review_turn.py: a send-back closes the review waits	M	no
T2	Review deadman reads the turn	hermes-home	scripts/lib/review_deadman_core.py	T1,C1,R1	test_deadman_turn.py: an approved card waiting to land pages nobody	M	no
K1	kanban_db: wait readers	hermes-agent	hermes_cli/kanban_db.py	W1	test_kernel_wait_readers.py: a creation hold is released by its parents after its events are pruned	M	no
K2	kanban_db: actor helpers, canonical assignee	hermes-agent	hermes_cli/kanban_db.py	K1,C2	test_canonical_assignee.py: a card assigned to apollo lands in todo, not ready	M	no
K3	Retire the _review-hold assignee	hermes-agent	hermes_cli/kanban_db.py; hermes_cli/kanban_pr_acceptance.py; gateway/kanban_watchers.py	K2,T1,T2,D4	test_no_review_hold_assignee.py: a handback with an open PR keeps its assignee and opens a checks wait	M	no
K4	kanban_db: attribute readers, drop the after-merge event search	hermes-agent	hermes_cli/kanban_db.py	K3,P6,L1	test_kernel_attr_readers.py: the handback scope comes from rows, not from paths in prose	M	no
C3	Actor readers in hermes-agent	hermes-agent	hermes_cli/kanban_identity.py; hermes_cli/kanban_worker_policy.py; hermes_cli/kanban_close_on_guard.py; hermes_cli/model_policy.py; gateway/kanban_boomerang_wake.py; gateway/kanban_wake_defer.py; gateway/kanban_notify_suppress.py; tools/kanban_tools.py	C2,X1,W3	test_actor_readers.py: every reader gives the same kind for each author in the registry	M	no
C4	our_authors and operator_identity become wrappers over the registry	hermes-home	scripts/lib/our_authors.py; scripts/lib/operator_identity.py; scripts/machine-identity-registry-lint.py; scripts/lib/our_authors_lint.py; scripts/lib/operator_identity_lint.py	C1	test_identity_wrappers.py: pr-only-ci-reds is a machine actor	S	no
C5	Private name lists in hermes-home; lint against new ones	hermes-home	scripts/pr-disposition.py; scripts/changes_hold.py; scripts/kanban-cross-session-watch.py; scripts/lib/machine_card.py; scripts/lib/pr_lifecycle.py; scripts/lints/minter-signature-lint.py; scripts/lints/raw-author-compare-lint.py	C4	test_no_private_author_lists.py: a file with its own author list is refused	M	no
Z1	Delete dead parsers: PR-gate text, placement prose, footprint call	hermes-agent	hermes_cli/kanban_pr_gate.py; hermes_cli/kanban_worker_pool.py; hermes_cli/kanban_host_capabilities.py; hermes_cli/kanban_studio_pin.py; hermes_cli/kanban_db_dispatch.py; hermes_cli/kanban_headroom.py	W2,W4,W7,P4,P5,P7,P8,K4	test_no_body_parsers.py: only kanban_db_attrs.py matches a body-line regex	M	no
F1	Retire the milestone QA gate	hermes-home	scripts/milestone-qa-gate.py; scripts/milestone-qa-rate.py; scripts/milestone-qa-gate-armed.sh; scripts/test_milestone_qa_gate.py; scripts/kanban-review-lane-lint.py; cron/jobs.json	-	kanban-review-lane-lint self-test: the milestone-qa-gate row is absent	S	yes
```

`vh:kanban-review-merge-pass.py` (71 lines of ask and park regexes) has no slice here. D1 and D4 both change that file, so its
owner there should take `open_waits` in the same pass.
