# D3: one record each for runs, card homes, owed wakes and delegation units

Card t_e9f4432d, 2026-12-23. Design only: this file changes no code.

Read at hermes-agent `fe3fafbf4cc` and hermes-home `6faed6dee38`. The audit read hermes-agent `fd3430acb0a7`, two commits earlier.
Live counts are read-only queries on the Studio, 2026-12-23 07:30-07:50 PT. "30 d" is the 30 days before that. Unless a board is named, a count is for the default board.
Line counts of functions were measured with `ast` (first line to last line, docstrings included).

## 1. Result

| Fault | State on main | What this note does |
|---|---|---|
| 1 run, claim, worker process | Open. The two claim copies agree today, but 45 SQL statements keep them so | One open run per card enforced by the database; a `run_workers` table |
| 2 card home | Half fixed. Open cards hold only two of the five shapes | Typed home, conversation id, creator columns |
| 3 wake subscription | Contained by repairs, not fixed. No bad row found on the default board | The subscription points at a conversation |
| 4 owed wake | Open, the largest one | An `owed_wakes` table that every wake path claims |
| 5 worker authority | Guarded, no typed record | One `Execution` value, read from the environment once |
| 6 delegation unit | Open | One SQLite store per profile; the JSON file and its mirror go |
| 7 board id | Half built (board registry, board select) | A board id inside each database and a `BoardRef` handle |
| 8 host and files | The run's host is **fixed on main**; readers were not moved. The workspace has no record | Move the readers; a `workspaces` table |

The central choice: every new record gets its own new module and table. `kanban_db.py` (25,503 lines, 48 commits in 30 d) is edited by one slice at a time. That is what lets the other slices run in parallel.

## 2. Premise check

Searched: the titles of unarchived cards on all 46 board databases (by keyword: ontology, home session, obligation, delegation, homeless, phantom, board id, authority, claim lock), the open PRs of both repos (7 in hermes-agent, about 40 in hermes-home), and the schema and migrations on main. No other card or open PR owns a fault in this group. The sibling design cards D1 (t_74abf93e) and D2 (t_72b137d0) were running; D1's branch held only an empty commit, so their field names could not be read.

Already on main:

| Work | State | Consequence here |
|---|---|---|
| `task_runs.host` (t_8bfdcc07) | **Finished.** 11,852 of 11,852 worker runs in 30 d have it. It equals the placement event on 9,305 of 9,305 runs that have the event | Do not add a host column. Only convert readers |
| `task_runs.no_worker_class` (t_4b313c15) | **Finished.** Every host-less run in 30 d carries a class | The run-kind discriminator exists |
| `tasks.workspace_of`, `tasks.origin_host` | Finished as columns; custody is still an event | The `workspaces` table replaces the event replay |
| Creator of a card | **Mostly recorded.** 5,538 of 5,582 `created` events in 30 d carry the actor session, and 197 differ from the home | Backfill the creator columns from it |
| Session-key-shaped homes | **Dead.** 24 cards on the default board and 1 on hermes-fork, all closed, newest 2026-10-01 | Rewrite those rows, delete the branch |
| Homeless cards | NULL ended 2026-09-24, `unhomed` ended 2026-10-18 on the default board. Three open cards elsewhere still have NULL (house-voice 2, fleetreview-iter5 1) | Small backfill |
| `kanban_db_board_registry.py`, `kanban_board_select.py` | Half built: they resolve board, file and card, but pass a slug on | The `BoardRef` slice finishes this |
| `obligations` table | **In daily use**, by hermes-home's reconciler: 1,824 opened and 1,814 resolved in 30 d. It records a pending *decision*, not a wake | Keep it; do not store wakes in it |
| Option C delegation runtime | Finished: 238 of 256 records in the default registry are card-backed | The design's own text names the JSON file as delivery truth; fault 6 changes that |
| `SqliteRecordStore` and the Linear backend | In progress (26 commits to `kanban_linear_out.py` in 30 d) | Capture triggers watch title, body, status, assignee and priority only. The new tables and columns are outside them |

Nothing here was found abandoned.

## 3. Audit check

All cited sites were looked up at current main. Every named function exists. Repeated greps gave the same totals (51 claim-clearing lines, 18 synthetic-run lines, 42 pseudo-home lines, 33 home resolvers, 78 authority predicates, 27 and 23 delegation-board lines, 9 `== DEFAULT_BOARD`). Corrections:

1. **Lane 2 issue 12, "the run's host sits in event payloads": wrong.** `task_runs.host` exists and is complete. Dropped as a fault; about a dozen modules still read the event.
2. **Lane 2 issue 12 misses that a run has two hosts.** The worker process runs on the dispatcher's machine; its tools run on the pool host. All 47 live runs sampled had claim host `mac-studio-m3u` and a different `host`. One "host" field would be wrong.
3. **Lane 2 issue 1, "gateway-created cards hold a session key": no longer true.** See section 2.
4. **Lane 2 issue 2, "missing parts open a second session": not happening now.** 0 of 568 subscriptions lack a user id or chat type. Of 1,169 Discord chats, 11 ever had two keys and none had two active in 30 d. One old row on clanker-voice-backlog lacks a chat type.
5. **Lane 2 issue 5, "an obligations table exists but the wake code does not use it": true but misleading.** It is a different record with an active owner.
6. **Lane 1 issue 8 undercounts.** Its grep covers two files (51 lines). The repo has 63 such lines in 9 files, in 45 `UPDATE tasks` statements across 11 files that write any claim column.
7. **Lane 1 issue 8 implies the copies drift.** On 49 running cards all five mirrored columns agreed. The residue is 31 closed cards with a leftover claim, none newer than 2026-09-29.
8. **Lane 1 issue 8 says about 750 lines.** The functions it names measure 601, and most of them prove a process is dead. That part stays.
9. **Lane 1 issue 11 says about 400 lines.** The functions it names measure 254.
10. **Lane 2 issue 4: the stores differ in membership, not in state.** Default profile: 256 JSON records, 63 table rows, 17 in both. Those 17 agree. 239 are only in JSON and 46 only in the table, because the two stores prune by different rules.
11. **Lane 6 issue 9 says about 600 lines.** The exemption tables measure 236 and the four functions 75.
12. **`_protocol_violation_history`** is defined at `kanban_db.py:22193`; the cited 22229 is inside it.
13. **Lane 1 issue 12 and lane 2 issue 11** are one fault, as the card says. Neither found an incident, and neither did this check.

Two defects found while checking (not in the audit):

- `hermes_cli/kanban_home_move.py:58` and `gateway/kanban_wake_defer.py:114` read key `session_id` from a subscription row, where the column is `thread_id`. Reproduced by calling both functions: `_same_chat` says a Telegram topic differs from itself, and two topics of one chat get the same deferred-wake key. Discord is unaffected because its thread is the chat. On a re-home to a topic that was already subscribed, the move would drop that subscription (read from `finish_move`, not run). Slices D3-09 and D3-12 fix them.
- 14 empty smoke-test board directories make every sweep log "ignoring phantom board dir". `agent.log` held about 3,000 of those lines for 16 minutes.

## 4. Rules for every slice

**Switch.** One helper, `hermes_cli/record_switch.py`, reads `records.<name>` from the board owner's config.

- `off`: today's code; the new record is not written.
- `shadow`: the new record is written, the old one is still read, and each read compares the two and logs `record_mismatch name=... key=...`.
- `on`: the new record is read. The old one is still written until the deletion slice.

Names: `run_workers`, `run_claims`, `workspaces`, `conversations`, `card_homes`, `owed_wakes`, `delegation_units`, `executions`, `board_refs`. An unreadable config means `off`.

**Order.** Additive write, then readers, then deletion. A deletion slice needs a replay of a copied board (all rows) and a restart drill with zero mismatches. It does not wait for a calendar soak. After a deletion, the way back is a revert.

**Mixed versions.** Gateways and workers run different code for a while. So columns are added and never renamed, new writes use `INSERT OR IGNORE` or a compare-and-set, and an old process must be able to ignore every new table.

**Raw readers in hermes-home.** About 27 files read `tasks.session_id`, 35 name a claim column, and about 20 name a wake or delegation JSON store. This is why the old columns stay as mirrors (decision 1), and why hermes-home has its own slices.

**Fields needed from the siblings** (not designed here):

- D1: a review record that carries the reviewer's verdict, so that a verdict stops creating a run.
- D2: `actors.actor_id` for an operator home; `tasks.work_kind` with a value `delegation_unit`; the actor kind on events (used by "did a human act on this card").

If D2 does not add `work_kind`, slice D3-22 adds it with the values `card` and `delegation_unit`.

## 5. Fault 1: run, claim and worker process

**Measured.** Of 22,498 runs in 30 d, 10,646 (47 %) started no worker: 8,279 operator actions, 1,361 synthetic, 1,006 refused before a start. 11,806 ended worker runs have `worker_pid` NULL, because the reaper clears it once the process is gone. After that only events say a process existed, and no field holds its exit code.

**Record A: the claim is the open run.** A partial unique index `idx_runs_one_open` on `task_runs(task_id) WHERE ended_at IS NULL` makes a second claim impossible. No card on any of the 46 databases has two open runs, so it can be created today. Two triggers on `task_runs` copy the claim columns to `tasks` when a run opens or changes, and clear them when it ends. The triggers become the only writer of `tasks.claim_lock`, `claim_expires`, `worker_pid`, `worker_started_at` and `last_heartbeat_at`.

Two cancelled house-voice cards (t_624deb3f, t_d4b1498b) still have an open run. The migration ends such runs first, with outcome `reclaimed`.

**Record B: `run_workers`**, one row per worker process (section 13). Writers: the launcher (`_set_worker_pid`), the worker (`adopt_worker_pid`, `_record_losing_worker`) and the reaper, all through `kanban_run_workers.py`.

**Readers to convert.** Process evidence: `kanban_db_dispatch.py`, `kanban_db.py`, `agent/delegation_context.py`, `kanban_headroom.py` (reservation id). Claim readers need no edit, because the mirror stays.

**Deletable, about 156 lines:** 63 clearing lines (9 files), `_backfill_legacy_inflight_runs` 48, `_extend_run_claim` 6, and the two worker-log readers 39 (`kanban_db_dispatch.py`) once the exit code is on the row.

**Must stay.** Pid plus fingerprint comparison, the owner window before any signal, `_prior_worker_still_alive`, the lineage-tag reaper and `reconcile_orphaned_running`. A process can die without writing anything, so its death must be proven from outside.

**Handoff notes on runs nobody attempted** stay where they are for now; see decision 2.

**Order:** D3-00, D3-03 and D3-04, D3-07, D3-25. **Switches:** `run_workers`, `run_claims`.

## 6. Fault 2: a card's home

**Measured.** Open cards on the default board: 487 raw session ids and 6 `operator:apollo`, the only operator value ever used. The 487 cards share 57 home sessions. 56 of them were found in the default profile's store, and all 56 have a session key.

The guard and the wake disagree about what a home is. The guard (`home_ids`) follows parent links with the same session key, so an unlinked `/new` in the same chat is foreign. The wake (`resolve_owner`) follows the session key alone, so it wakes that new session about cards it may not touch. This is decision 3.

**Record C: `conversations`**, one row per chat lane, in one database for all profiles: `<root>/gateway/conversations.db`. The session key cannot be the id, because the code already rewrites keys (`rekey_profile_routing`, `migrate_discord_session_keys`, Matrix room-shape changes). The key is an attribute; the id never changes. Only the gateway's `SessionStore` writes it. A CLI or TUI session gets a row with no key the first time it homes a card.

**Card columns** on `tasks`: `home_kind` (`conversation`, `operator`, `none`), `home_conversation_id`, `home_actor_id` (D2), `creator_session_id`, `creator_class`. Writers: `create_task`, `set_task_session`, `rehome_card`. `session_id` stays as a mirror of the conversation's current session.

**Readers to convert:** `kanban_db.py` (11 statements), `kanban_db_notify.py`, `kanban_home_index.py`, `kanban_session_closeout.py`, `kanban_overlap.py`, `kanban_needs.py`, `gateway/kanban_home_route.py`, `gateway/kanban_watchers_home.py`, `gateway/kanban_owner_wake.py`, `gateway/kanban_boomerang_wake.py`, `gateway/kanban_orphan_menu.py`, `plugins/kanban-home-cards`, the dashboard plugin and `kanban.py`.

**Deletable, about 236 lines:** `creator_stamp_is_session_key` 21, `find_homeless_open_tasks` and `backfill_unhomed` 43, `_cmd_home_lint` 38, `session_owner_profile` 46, `session_home_target` 42, `_route_chat_session` 26, `_ended_home` 20. The two regexes that parse the `origin:` line go too. The line itself stays as text for people.

**Must stay.** `check_home_session` (118 lines) is a real authority check; it gets simpler inputs. Refusing a create with no home stays.

**Order:** D3-01, D3-08, D3-09, D3-10, D3-24. **Switches:** `conversations`, `card_homes`.

## 7. Fault 3: a wake subscription

**Record:** `kanban_notify_subs.conversation_id`. The address columns stay, because a passive line can go to a channel that is not a conversation, such as #logs. The rule is: a row that wakes must have a conversation id; a row that only notifies may have an address alone. Writer: the subscribe functions in `kanban_db_notify.py`.

**Reader:** `_build_wake_source` reads the conversation and uses its stored key, so nothing is rebuilt. If the row names a conversation that does not exist, the wake becomes a passive line and is logged. It never opens a session.

**Deletable, about 806 lines:** `_live_chat_participants` 183, `backfill_notify_sub_user_ids` 217, `_cmd_notify_repair` 163, `_cmd_notify_repair_dedupe` 60, `routing_key_carries_identity` 70, `resolve_wake_participant` 45, `resolve_wake_identity` 39, `_origin_is_subscriber` 29. In hermes-home, `kanban-phantom-sub-lint.py` 242.

**Must stay.** `assert_unique_routing_entries` and `SessionKeyConflict` in `routing_identity.py`: they guard the routing index itself. `canonical_chat_type` stays at the inbound edge.

**Order:** D3-09 writes, D3-11 reads, D3-26 deletes. **Switch:** `conversations`.

## 8. Fault 4: an owed wake

**Measured.** Four stores hold parts of one fact:

- `kanban_boomerang_wake.json`: 8 open claims, 16 restart counters, 4 blocked counters, 39 dead letters.
- Its archive: 8,035 closed claims from 7 d, 3.0 MB. Each state read parses the whole archive.
- `kanban_owner_wake.json` and `kanban_pending_wakes.json` (both had nothing pending).
- An in-memory map of wakes already carried, which a restart loses.

In those 7 d, 66 claims were keyed `#restart` or `#deferred`, and 65 of 7,977 events had more than one claim. In 30 d the board got 9,137 `notify_suppressed` and 3,760 `mechanical_wake` events.

**Record:** `owed_wakes` in the board's own database, next to the event that causes the wake (section 13). Unique on card, cause event and recipient conversation. A second path that sees the same event finds the row and does nothing. Retries raise `attempts` on the same row, so key suffixes and separate counters are not needed.

**Writers:** the notifier, owner-wake, the deferral tick and boomerang, all through `kanban_wakes.py`. A state change is a compare-and-set on `gen`. If a row cannot be written, the caller does not move its event cursor.

**Why not extend `obligations`?** An obligation is a decision with a human or job as holder and an escalation clock. A wake is one delivery attempt. One decision may cause several wakes; a wake may cause no decision. The reconciler's wake text is parsed back for obligation ids today (`obligation_wake`); after D3-12 and D3-14 the ids travel as message metadata.

**Deletable, about 731 lines:** `BoomerangWakeState` 524, `PendingWakes` 78, `row_key` 5, `mark_carried`, `is_carried` and `_carried_key` 43, `claim_key` 2, `_restart_successor` 5, `_episode_claims` 27, `_release_deferred` 47. The two obligation-text functions (62) follow when no producer sends text. The audit's 1,200 is high.

**Must stay.** The freshness check at send time and at dequeue (`kanban_wake_freshness`), `stale_surface_reason` (123; D1 and D2 records will shorten it), the load gate, coalescing, the dead-channel check and every stop file.

**Finding outside this design:** 28 obligations on the default board are open and unclaimed, the oldest 43 days. That is the reconciler's backlog, not a wake fault.

**Order:** D3-00, D3-11, D3-12, D3-13, D3-14. **Switch:** `owed_wakes`. The import of open JSON claims runs once, under the state lock, before the first claim in `on`.

## 9. Fault 5: worker authority

**Measured.** 59 files name the worker environment variables on 224 lines. Predicate calls: 78 lines.

**Record:** a frozen `Execution` value in `agent/execution.py`: id, kind, parent, session, card, run, board and grant. It lives in one ContextVar. `from_process_env()` is the only reader of the variables and runs once at boot. Delegate children, cron jobs and gateway turns enter their own `Execution`. There is no table: the lasting parts already have rows (run, run worker, delegation unit), and a row per turn would have no reader.

**Readers to convert:** the 38 other files that call the predicates, by area: tools, agent and CLI, `kanban_tools.py`.

**Deletable, about 90 lines.** The gain is not size. It is one place that decides who is asking.

**Must stay, because process inheritance is real:** the owner-pid stamp and its one-time claim, `scrub_kanban_env`, `kanban_path_is_fenced`, `spare_dispatched_workers`, the ancestry check in `kanban_work_obligations.py`, and the lineage tag with its reader lint. An in-memory value cannot protect against a nested process.

One hole remains: a task variable with no owner stamp counts as authority. See decision 4.

**Order:** D3-02, D3-15, D3-16 to D3-18. **Switch:** `executions`; in `off` the predicates run today's code.

## 10. Fault 6: a delegation unit

**Record:** `delegation_units` in one small SQLite file per profile, `<profile home>/state/delegation_units.db`. It holds state, attempt, cancel, outbox and delivery claim. It replaces both `async-delegations.json` (9.9 MB in the default profile, rewritten whole on a change) and the `async_delegations` table. The card points at the unit by column, not by JSON in its body. Location is decision 5.

**Writer:** `tools/async_delegation_store.py` keeps its function names; only what is behind them changes. The runner and the gateway already go through it.

**Readers to convert:** `tools/async_delegation.py`, `tools/async_delegation_kanban.py`, `tools/delegation_unit_worker.py`; through the public functions `gateway/run.py`, `run_startup.py`, `slash_commands_status.py`, `cli_shutdown.py`; and hermes-home scripts that open the file or the table.

**Deletable, about 428 lines.** In `async_delegation.py`, 318: `_sync_completion` 73, both recover functions 116, `_publish_restartable_completion` 36, `_reconcile_terminal_event_receipt` 31, `_persist_dispatch` 26, `_same_completion_event` 22, `_persist_completion` 7, `_canonical_terminal` 7. In `async_delegation_kanban.py`, 110: `_cancelled_with_live_card` 29, `_refresh_cardless` 27, `_archive_stale_cards` 21, `_replay_cancels` 18, the body functions 15. The unit's owner-death rule is rewritten inside the store.

**Must stay.** `drain_profile` in a shorter form, `_lost_card`, `lineage_processes` and `_kill_leftovers`: a unit's process can still die silently.

**The delegations board.** The fault is real but small (23 checks in 6 files, no incident). Replace the slug checks with `work_policy(task)`, which returns retry, runner and capacity rules from `tasks.work_kind`. `create_task` on the delegations board is the only place that sets `delegation_unit`, and a trigger refuses a later change. This keeps the author's rule that a writable file must not switch a runner. A unit without any card is not proposed: the card gives it supervision that works.

**Order:** D3-19, D3-20, D3-21, D3-22. **Switch:** `delegation_units`.

## 11. Fault 7: a board's id

**Record:** a one-row table `board_identity` in each database: `board_id`, slug, creation time. The id is written once at first open. An export keeps it as `source_board_id`; an import makes a new id.

**Handle:** `BoardRef(board_id, slug, db_path, state_dir)`. Sweeps yield refs, and `connect()` accepts one. A ref already names its file, so there is no slug to resolve again and no pin to contradict. The dispatcher adds the board id to the worker's environment. On connect, a worker whose pinned file holds another id is refused.

**Deleted (D3-23, three parts: PR 2143, PR 2936 and the one that removed it).** The sweep exemption in `kanban_db.py`: a marked slug type, a thread-local scope and a marking iterator. A sweep now opens each board by its handle (`kanban_board_ref.swept`). What still has only a board's name in a machine flow (the dispatcher's probes after its tick, a claimed delivery's wake) opens it under `pin_first_board_resolution()`.

**Must stay.** The live-board write refusals, the sandbox variable, the pin's precedence, and `_refuse_if_pin_contradicts_board_arg` for callers that still pass a bare slug. The alias map is empty today; it stays as the lookup for old slugs. The layout of `default` is decision 6.

**Order:** D3-00, D3-23, D3-24. **Switch:** `board_refs`.

## 12. Fault 8: where a run executes and where its files live

**Host: fixed.** Readers move from the placement event to `task_runs.host`: `kanban_worker_pool.running_by_host`, `kanban_db_workspace.bind_host`, `kanban_gate_tick.py`, `kanban_ops.py`, `kanban_admit.py`, `kanban_capability_exclude.py`, `kanban_placement_view.py`, `kanban_placement_gates.py`, `kanban_placement_block.py`, `kanban_studio_allowlist.py`. **Trap:** these readers treat "no event" as "ran on the Studio". The column says `studio` for that and NULL for "no worker started". A plain swap would count refused runs as Studio runs.

**Files: `workspaces`** (section 13), one row per directory on one host. In 30 d: 547 to 549 `workspace_held` events, 279 resets, 12 finished carries. 155 of 163 open cards agree between `origin_host` and their last run's host; the other 8 are the cases the event replay exists for. Writers: `record_placement`, the carry code, and the reset and retention code, through `kanban_workspaces.py`.

**Deletable, about 190 lines:** `_ran_on_studio_at_current_path` 54, `carried_host`, `carried_ids` and `carry_path_shared` 45, `backfill_origin_hosts` 28, `remote_run_host` 17, `bind_host` 20, and about 26 lines of event parsing in the readers above.

**Must stay.** The ssh and directory probes (`remote_workspace_has_content`, `local_workspace_has_content`, `_git_binding`; 131 lines). A row can say where files should be; only a probe proves they are there before something is deleted. The boot-placement check stays too.

**A run's file writes (lane 6 issue 9).** `run_workers` gives the watch the process and the time window, which replaces the transcript guess. Stopping such writes needs isolation; see decision 7.

**Order:** D3-06 now; D3-05, D3-07, D3-25. **Switch:** `workspaces`.

**A reader follows its path.** A card made with `--workspace-of` is bound to the host that holds the path it copied. When the owner drops that directory or gives it to a `--continues` child, and then runs elsewhere, the reader stays. The rule is the same in `off`, `shadow` and `on`.

**Custody of a carried directory** lasts as long as the directory, also when its card is closed. It ends when Kanban removes the directory on its host (event `workspace_removed`; a carry or run there after that event starts it again), and goes to the other card when a `--continues` card takes the directory over. A `record_fallback name=workspaces` line in the gateway log means that only an event told of a carry: run the backfill.

**Turning `workspaces` on:**

1. Back the boards up with their own command, `bash ~/.hermes/scripts/kanban-boards-backup.sh`. It retries under a busy writer, checks the copy, and prints nothing when it worked. Do not run a bare `sqlite3` `VACUUM INTO` or `.backup` on a live board file.
2. In the root `config.yaml`, set `workspaces: 'shadow'` under `records:` (quoted).
3. `python -m hermes_cli.kanban_workspaces backfill` (a dry run), then the same with `--apply`. It also records a drop that was made in `off`, and a carry by a card that has closed since. It lists a carry it cannot settle as `undecided` and writes nothing for it. Do this for each board that has carries (`--board`).
4. `python -m hermes_cli.kanban_workspaces compare` exits 0, and `grep 'record_mismatch name=workspaces' ~/.hermes/logs/gateway.log` finds nothing.
5. Run step 3 again, then set `'on'`. After any time in `off`, start again at step 2.

## 13. Pinned interface

Slices D3-00, D3-01 and D3-02 add exactly this. Later slices call it and do not change it.

```sql
-- board database (D3-00)
CREATE TABLE run_workers (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL,
  task_id TEXT NOT NULL,
  process_host TEXT NOT NULL,   -- machine that runs the worker process
  exec_host TEXT,               -- where its tools run; equals task_runs.host
  pid INTEGER NOT NULL,
  fingerprint TEXT NOT NULL,    -- 'unverified' when capture failed
  start_token REAL, boot_id TEXT, pgid INTEGER, sid INTEGER,
  recorded_by TEXT NOT NULL CHECK (recorded_by IN ('launcher','worker')),
  claim_lost INTEGER NOT NULL DEFAULT 0,
  reservation_id TEXT, reservation_via TEXT,
  state TEXT NOT NULL CHECK (state IN ('live','ended')),
  exit_code INTEGER,
  exit_reason TEXT CHECK (exit_reason IN
    ('clean','nonzero','signalled','reaped','quota','protocol_violation','lost')),
  spawned_at INTEGER NOT NULL, ended_at INTEGER,
  UNIQUE (run_id, pid, fingerprint));

CREATE UNIQUE INDEX idx_runs_one_open ON task_runs(task_id) WHERE ended_at IS NULL;  -- D3-04

CREATE TABLE workspaces (
  id TEXT PRIMARY KEY,          -- 'ws_' + 12 hex
  owner_task_id TEXT NOT NULL,
  host TEXT NOT NULL,           -- 'studio' or a pool host id
  path TEXT NOT NULL,
  kind TEXT NOT NULL,           -- tasks.workspace_kind values
  state TEXT NOT NULL CHECK (state IN ('placeholder','live','held','carrying','moved','gone')),
  holder_run_id INTEGER,
  source_id TEXT,               -- the workspace this one was carried from
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
CREATE UNIQUE INDEX idx_workspaces_place ON workspaces(host, path)
  WHERE state NOT IN ('moved','gone');

CREATE TABLE owed_wakes (
  id TEXT PRIMARY KEY,          -- 'ow_' + 12 hex
  task_id TEXT NOT NULL,
  cause_event_id INTEGER NOT NULL,       -- task_events.id
  recipient TEXT NOT NULL,      -- conversation_id
  trigger TEXT NOT NULL,        -- the owner-wake TRIGGER_* and disposition row names
  state TEXT NOT NULL CHECK (state IN
    ('owed','deferred','claimed','delivered','handled','dropped','dead')),
  reason TEXT, not_before INTEGER,
  attempts INTEGER NOT NULL DEFAULT 0,
  holder TEXT CHECK (holder IN ('notifier','owner_wake','boomerang')),
  holder_boot_id TEXT, claim_expires INTEGER, delegation_id TEXT,
  outcome TEXT, detail TEXT,    -- detail: JSON owned by the holder
  gen INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
  UNIQUE (task_id, cause_event_id, recipient));

CREATE TABLE board_identity (
  singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
  board_id TEXT NOT NULL,       -- 'brd_' + 16 hex
  slug TEXT NOT NULL, source_board_id TEXT, created_at INTEGER NOT NULL);

-- added columns, all NULL on old rows
-- tasks: home_kind, home_conversation_id, home_actor_id, creator_session_id, creator_class
-- kanban_notify_subs: conversation_id

-- <root>/gateway/conversations.db (D3-01)
CREATE TABLE conversations (
  conversation_id TEXT PRIMARY KEY,      -- 'cnv_' + 16 hex, never reused
  profile TEXT NOT NULL,
  session_key TEXT,             -- NULL for a CLI or TUI conversation
  platform TEXT NOT NULL, chat_id TEXT, thread_id TEXT, chat_type TEXT, scope_id TEXT,
  participant_id TEXT, participant_alt_id TEXT, transport_profile TEXT,
  current_session_id TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('live','dead')),
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
  UNIQUE (profile, session_key));
CREATE TABLE conversation_sessions (
  profile TEXT NOT NULL, session_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
  started_at INTEGER NOT NULL, PRIMARY KEY (profile, session_id));
```

```python
# hermes_cli/record_switch.py
def mode(name: str) -> Literal["off", "shadow", "on"]        # unreadable config -> "off"

# hermes_cli/kanban_run_workers.py
def record(conn, *, run_id, task_id, process_host, exec_host, pid, fingerprint,
           recorded_by, claim_lost=False, **evidence) -> int  # idempotent on the unique key
def end(conn, *, run_id, pid, exit_reason, exit_code=None) -> bool   # False: no live row
def for_run(conn, run_id) -> list[RunWorker]                  # [] = none recorded

# hermes_cli/kanban_workspaces.py
def place(conn, *, task_id, host, path, kind, run_id=None) -> str
def move(conn, workspace_id, *, host, path) -> str            # new row; old one becomes 'moved'
def set_state(conn, workspace_id, state, *, holder_run_id=None) -> bool
def current(conn, task_id) -> Workspace | None                # follows workspace_of

# hermes_cli/kanban_wakes.py
def owe(conn, *, task_id, cause_event_id, recipient, trigger, detail=None) -> tuple[str, bool]
        # (id, created); created=False: another path already owes it
def claim(conn, wake_id, *, holder, boot_id, expected_gen, lease_s) -> bool
def defer(conn, wake_id, *, expected_gen, not_before, reason) -> bool
def settle(conn, wake_id, *, expected_gen, state, outcome, detail=None) -> bool
def open_for(conn, *, recipient=None, task_id=None) -> list[OwedWake]
def attempts(conn, *, task_id, trigger) -> int                # replaces the retry counters

# hermes_cli/kanban_board_ref.py
@dataclass(frozen=True)
class BoardRef: board_id: str; slug: str; db_path: Path; state_dir: Path
def resolve(slug: str) -> BoardRef                            # raises BoardNotFound
def each() -> Iterator[BoardRef]                              # skips and logs an unreadable board

# hermes_cli/conversations.py
def upsert(source, *, profile, session_key, session_id) -> str      # gateway SessionStore only
def rekey(conversation_id, new_key) -> bool
def get(conversation_id) -> Conversation | None
def of_session(session_id, *, profile=None) -> str | None

# agent/execution.py
KINDS = ("dispatched_worker", "delegate_child", "delegation_unit", "cron_job",
         "gateway_turn", "cli", "nested", "unknown")
@dataclass(frozen=True)
class Execution:
    execution_id: str; kind: str; parent_id: str | None
    session_id: str; root_session_id: str
    task_id: str | None; run_id: int | None; board_id: str | None
    owns_card: bool
def current() -> Execution                                    # never None; kind "unknown" owns nothing
def enter(execution) -> ContextManager[Execution]
def from_process_env() -> Execution                           # called once at boot
```

**A failed read is never an empty answer.** `None`, `[]` and `False` mean the store was read and has no such row. If the store cannot be read, board functions let `sqlite3.Error` pass, and `conversations` raises `ConversationStoreUnavailable`. A caller must keep the wake, the claim or the workspace in that case.

## 14. Owner decisions

**Decision 1: the claim columns on `tasks`.**
Problem: claim state is on both rows, and 45 statements in 11 files write the card's copy. 35 hermes-home files name these columns.
- A. Remove the columns. Catch: all 35 files and every running process must change on the same day.
- B. Keep them, written only by a trigger. Catch: the data is still there twice, but it cannot disagree.
- C. Leave it. Catch: each new exit path must remember to clear them.

Recommendation: **B**.

**Decision 2: runs that nobody attempted.**
Problem: 10,646 of 22,498 runs in 30 d (47 %) had no worker. They exist to carry a note or a verdict.
- A. A separate handoff table. Catch: 61 hermes-home files read `task_runs`, and many want these notes.
- B. Keep the rows, and let D1's review record take the verdicts (1,738 operator and 848 refused `changes_requested` runs). `no_worker_class` marks the rest. Catch: a run is still not always an attempt.
- C. Stop writing them. Catch: the notes are lost.

Recommendation: **B** now. Look at A again once D1 is live and the rest can be counted.

**Decision 3: does a fresh `/new` in the same chat own the chat's cards?**
Problem: the guard says no and the wake says yes. It is rare: 1 of the 51 takeovers in 30 d whose sessions could both be found came from the same chat. For another 555 the acting session is not in any store, mostly scripts.
- A. Yes, the chat owns them. Catch: a deliberately fresh session also gets the old cards.
- B. No, only linked sessions. Catch: those cards need a new home at each `/new`, or their wakes reach nobody.
- C. Ask at `/new`. Catch: one more question each time.

Recommendation: **A**. It is what the wake does already, and it makes home one lookup.

**Decision 4: a task variable without an owner stamp.**
Problem: such a process counts as the card's worker. The code keeps this for hand-started workers, old dispatchers and tests. How often it happens was not measured.
- A. Refuse it. Catch: a hand-started worker needs an explicit flag, and test fixtures need the stamp.
- B. Log it for a week, then refuse. Catch: the hole stays open that long.
- C. Keep it. Catch: any script that sets one variable can close a card.

Recommendation: **A**, with the flag. The dispatcher on main stamps every worker.

**Decision 5: where the delegation record lives.**
Problem: 256 JSON records and 63 table rows, only 17 in both.
- A. The profile's `state.db`. Catch: it shares a write lock with live transcripts, and that wait has already caused 6 to 8 s stalls (t_ad0710c9).
- B. Its own small SQLite file. Catch: one more file to back up and check.
- C. Keep JSON and drop the table. Catch: 9.9 MB is rewritten on each change, and delivery claims need a new lock.

Recommendation: **B**.

**Decision 6: the `default` board's location.**
Problem: it is at `<root>/kanban.db`, every other board under `boards/<slug>/`. 39 hermes-home files name a `kanban.db` path.
- A. Move it. Catch: a stop window for all gateways, and any missed script would open an empty file.
- B. Leave it; `BoardRef` hides the difference. Catch: two layouts remain, in one function.
- C. Move it and leave a symlink. Catch: one file then has two paths, and the pin check and other path comparisons must all learn that.

Recommendation: **B**.

**Decision 7: a run that writes outside its workspace.**
Problem: runs share the owner's login on pool hosts, so a write names no run. The watch carries 236 lines of exemptions.
- A. A login per run or per host. Catch: this was the retired `kanbanw` design; it brings back key and permission work on every host.
- B. A mount sandbox per run. Catch: strongest, but it would break workers that rightly use host tools, and it does not exist on macOS.
- C. Keep the watch and name the run from `run_workers`. Catch: it reports, it does not prevent.

Recommendation: **C** now, and B as its own project if a real leak appears.

## 15. Risks

1. **Three designs, one schema block.** D1, D2 and D3 all add tables to `kanban_db.py` and its migration. Merge the three skeleton slices as one PR, or fix their order, before any other slice starts. The `kanban_db.py` chain here is six slices long and sets the pace of the wave.
2. **The claim trigger touches every worker start and end.** A mistake can stop all dispatch or allow two workers on one card. D3-04 needs a replay over a full board copy and a two-claimer race test before `on`.
3. **Moving open wakes from JSON to rows can lose or repeat a wake.** The import must run once, and an old and a new gateway must not both deliver. Until the import is marked done, a repeated turn is the accepted failure, never a lost one.

Smaller: `tests/hermes_cli/fixtures/kanban_callsite_map.json` and `scripts/kanban_board_access_exceptions.json` changed 23 times each in 30 d. The first is owned below by the slices that edit `kanban.py` or `kanban_tools.py`. The second is edited only by D3-00 and D3-29; removing raw access does not turn that lint red.

## 16. Not reached

- D1's and D2's field names (not published yet).
- `_dispatch_once_locked`, most of `complete_task`, `kanban_survivor.py` and most of `async_delegation_store.py` were not read in full.
- The hermes-home reader counts are from grep; some files may name a column only in a comment.
- The state files of other profiles were counted, not studied. Aegis has its own wake files, so its import is a separate run.
- No slice test was run. The "red on main" column states what should fail today, from reading the code.

## 17. Carve table

Tab separated. "Owned files" are the files a slice may edit, plus its own new test file. Two slices share a file only when one depends on the other; a script checked this over the whole table.
Paths: `vc/` is `hermes_cli/`, `gw/` is `gateway/`.

Starts at once: D3-00 and D3-06. Longest chain: 11 slices. Sizes: 3 S, 15 M, 12 L. Numbers in the last column are the decisions in section 14.

```tsv
slice id	title	repo	owned files	depends on	test red on main, green after	size	owner decision
D3-00	Skeleton: board tables, columns, store modules, switch	hermes-agent	vc/kanban_db.py, vc/kanban_db_connect.py, vc/kanban_transfer.py, vc/config_defaults.py, scripts/kanban_board_access_exceptions.json, new vc/record_switch.py, new vc/kanban_run_workers.py, new vc/kanban_workspaces.py, new vc/kanban_wakes.py, new vc/kanban_board_ref.py	none	test_kanban_d3_schema.py: a legacy board opened once has every pinned table and column; owe() twice returns one row	L	no
D3-01	Skeleton: conversations store	hermes-agent	new vc/conversations.py	D3-00	test_conversations.py: rekey keeps the id; an unreadable file raises, never None	M	no
D3-02	Skeleton: Execution value	hermes-agent	new agent/execution.py	D3-00	test_execution.py: a nested process with the parent's variables owns no card	S	no
D3-03	Write run_workers at spawn, adopt, reap and exit; record carries	hermes-agent	vc/kanban_db_dispatch.py, vc/kanban_worker_exit.py	D3-00	test_kanban_run_workers.py: after the reaper ran, the run still names pid, host and exit reason	M	no
D3-04	One open run per card; claim mirror triggers	hermes-agent	vc/kanban_db.py, vc/kanban_db_connect.py	D3-00	test_kanban_one_open_run.py: a second open run is refused; ending a run clears the card's claim with no UPDATE tasks	L	yes (1)
D3-05	Workspace rows: placement, carry, reset, custody readers	hermes-agent	vc/kanban_worker_hosts.py, vc/kanban_carry_background.py, vc/kanban_continuation.py, vc/kanban_db_workspace.py	D3-03	test_kanban_workspaces.py: custody survives deletion of the carry event	L	no
D3-06	Placement readers use task_runs.host	hermes-agent	vc/kanban_worker_pool.py, vc/kanban_ops.py, vc/kanban_admit.py, vc/kanban_capability_exclude.py, vc/kanban_placement_view.py, vc/kanban_placement_gates.py, vc/kanban_placement_block.py, vc/kanban_studio_allowlist.py, gw/kanban_gate_tick.py	none	test_kanban_run_host_readers.py: with the placement event removed, running_by_host still counts the run; a refused run is not a Studio run	M	no
D3-07	Reservation id read from run_workers	hermes-agent	vc/kanban_headroom.py	D3-03	test_kanban_reservation_row.py: a run's reservation is released with the event removed	S	no
D3-08	Gateway writes conversations on create, rotate, switch, rekey	hermes-agent	gw/session.py, hermes_state_gateway.py	D3-01	test_conversation_writer.py: /new, compression and a Matrix shape change keep one conversation id	M	no
D3-09	Cards and subscriptions store home, creator and conversation; topic key fix in home move	hermes-agent	vc/kanban_db.py, vc/kanban_db_graph.py, vc/kanban_db_notify.py, vc/kanban_home_move.py, tools/kanban_tools.py, tests/hermes_cli/fixtures/kanban_callsite_map.json	D3-04 D3-08	test_kanban_card_home_columns.py: a new card has home kind, conversation and creator; re-home to a subscribed Telegram topic keeps its subscription	L	yes (3)
D3-10	Home readers use the conversation	hermes-agent	vc/kanban_home_index.py, vc/kanban_needs.py, vc/kanban_session_closeout.py, vc/kanban_overlap.py, vc/kanban_work_obligations.py, gw/kanban_home_route.py, gw/kanban_watchers_home.py, gw/kanban_orphan_menu.py, plugins/kanban-home-cards/__init__.py, plugins/kanban/dashboard/plugin_api.py	D3-09	test_kanban_home_after_new.py: guard, card list and wake give one answer after an unlinked /new	L	yes (3)
D3-11	Notifier wakes a conversation and writes owed_wakes	hermes-agent	gw/kanban_watchers.py	D3-09	test_kanban_notifier_conversation.py: a wake row with no user id still reaches the existing session; a missing conversation opens none	L	no
D3-12	Owner-wake and deferral on owed_wakes; obligation ids as metadata	hermes-agent	gw/kanban_owner_wake.py, gw/kanban_wake_defer.py, gw/kanban_alerts_home.py, gw/kanban_wake_freshness.py	D3-11	test_kanban_owed_wake_restart.py: restart between notifier delivery and owner-wake gives one turn; two topics keep two deferred wakes	L	no
D3-13	Boomerang claims, retries and handbacks on owed_wakes; one-time import	hermes-agent	gw/kanban_boomerang_wake.py, gw/kanban_wake_disposition.py	D3-12	test_kanban_boomerang_rows.py: a restart retry is attempt 2 of the same row; import runs once	L	no
D3-14	Reconciler and wake producers use owed_wakes and metadata	hermes-home	scripts/lib/card_mechanical_wake.py, scripts/obligation-reconciler.py, scripts/lib/review_deadman_core.py, scripts/detached-run.py	D3-13	test-card-mechanical-wake.py: the child receipt is found with the gateway JSON file absent	M	no
D3-15	Every entry point sets its Execution	hermes-agent	agent/delegation_context.py, vc/main.py, cron/scheduler.py, tools/delegation_unit_worker.py, gw/session_context.py	D3-02	test_execution_entry_points.py: worker, delegate child, cron job and unit runner each report their own kind	M	no
D3-16	Tool readers use Execution	hermes-agent	model_tools.py, tools/capability_gap_hooks.py, tools/code_kernel.py, tools/code_kernel_remote.py, tools/delegate_tool_sign_grant.py, tools/environments/delegated_child_qos.py, tools/environments/local.py, tools/environments/ssh.py, tools/rail_preflight.py, tools/send_message_tool.py, tools/session_model_tool.py, tools/terminal_tool_background.py, tools/terminal_tool_sudo.py, tools/vision_tools_history_budget.py, tools/web_search_budget.py	D3-15	test_execution_env_readers.py (tools): no file in the list reads the task variable	M	no
D3-17	Agent and CLI readers use Execution	hermes-agent	agent/agent_init.py, agent/chat_completion_helpers.py, agent/kanban_stop.py, agent/kanban_turn_recovery.py, agent/skill_utils.py, agent/system_prompt.py, agent/title_generator.py, agent/transports/codex_app_server.py, agent/turn_finalizer.py, agent/turn_iteration_prep.py, agent/turn_stop_gates.py, plugins/blackbox/__init__.py, vc/cli_single_query.py, vc/kanban_worker_exit.py, vc/kanban_worker_route.py, vc/kanban_identity.py, vc/kanban_placement_failfast.py	D3-03 D3-15	test_execution_env_readers_cli.py: no file in the list reads the task variable	M	no
D3-18	Kanban tools take authority from Execution; unstamped grant refused	hermes-agent	tools/kanban_tools.py, tests/hermes_cli/fixtures/kanban_callsite_map.json	D3-09 D3-15	test_kanban_tools_unstamped_grant.py: a task variable with no owner stamp cannot complete the card	M	yes (4)
D3-19	Delegation store on SQLite behind the same functions	hermes-agent	tools/async_delegation_store.py, new tools/delegation_unit_store.py	D3-00	test_delegation_unit_store.py: one state change writes one row, not the whole registry; the JSON import keeps every record	L	yes (5)
D3-20	Remove the delegation mirror and the card-body JSON	hermes-agent	tools/async_delegation.py, tools/async_delegation_kanban.py	D3-19	test_delegation_single_record.py: a unit finishes and is delivered once with no async_delegations row	L	no
D3-21	Delegation readers in hermes-home use one helper	hermes-home	new scripts/lib/delegation_units.py, hooks/kanban-worker-backstop/handler.py, scripts/async-delegation-fallback-watch.py, scripts/delegation-death-guard.py, scripts/self_heal_delegations.py, scripts/inflight.py, scripts/session-overview.py, scripts/lib/session_catch_up.py	D3-19	test-delegation-units.py: inflight lists a unit that exists only in the new store	M	no
D3-22	work_kind and work_policy replace the slug checks	hermes-agent	vc/kanban_delegations_board.py, vc/kanban_db_dispatch.py, vc/kanban_db.py, vc/kanban_survivor.py, gw/dead_home_wake.py, gw/kanban_owner_wake.py	D3-03 D3-09 D3-12	test_kanban_work_policy.py: a unit card is parked, not retried, whatever its board is called; work_kind cannot be updated	M	no
D3-23	BoardRef in sweeps, connect and the worker pin	hermes-agent	vc/kanban_db.py, vc/kanban_db_board_registry.py, vc/kanban_boards.py, vc/kanban_board_select.py, vc/kanban_budget.py, vc/kanban_db_dispatch.py, vc/kanban_identity.py, vc/kanban_ops.py, vc/kanban_placement_view.py, vc/kanban_work_obligations.py, plugins/kanban/dashboard/plugin_api.py, gw/kanban_watchers.py	D3-06 D3-10 D3-11 D3-17 D3-22	test_kanban_board_ref.py: a pin whose file holds another board id is refused; a sweep under a pin needs no exemption	L	yes (6)
D3-24	CLI: home labels, remove home-lint and notify-repair	hermes-agent	vc/kanban.py, vc/kanban_parser.py, tests/hermes_cli/fixtures/kanban_callsite_map.json	D3-10 D3-18 D3-23	test_kanban_cli_home.py: show prints the conversation, and the creator when it differs	M	no
D3-25	Delete claim-clearing lines and event replay for custody	hermes-agent	vc/kanban_db.py, vc/kanban_db_connect.py, vc/kanban_db_dispatch.py, vc/kanban_continuation.py, vc/kanban_worker_hosts.py, vc/kanban_handback_new_head.py, vc/kanban_placement_failfast.py, vc/kanban_priority_door.py, vc/kanban_superseded_open.py, vc/kanban_swarm.py, vc/kanban_terminal_pending.py, vc/kanban_transfer.py, plugins/kanban/dashboard/plugin_api.py	D3-05 D3-07 D3-23	test_kanban_claim_single_writer.py: no UPDATE tasks statement names a claim column	L	yes (1)
D3-26	Delete the wake identity rebuild	hermes-agent	gw/kanban_watchers.py, gw/routing_identity.py	D3-13 D3-23 D3-24	test_kanban_no_identity_rebuild.py: the notifier never reads the routing index to find a participant	M	no
D3-27	Retire the phantom-subscription lint; board scripts read the new columns	hermes-home	scripts/kanban-phantom-sub-lint.py, cron/jobs.json, scripts/kanban-cross-session-watch.py, scripts/kanban-orphan-scan.py	D3-14 D3-26	test-kanban-cross-session-watch.py: the home is read from the home columns, not from the origin line	M	no
D3-28	Placement watch names the run from run_workers	hermes-home	scripts/kanban-placement-watch.py	D3-03	test-kanban-placement-watch.py: a write inside one run's window names that run without a transcript	M	yes (7)
D3-29	Ratchet the raw-access list down	hermes-agent	scripts/kanban_board_access_exceptions.json	D3-20 D3-25 D3-26	check_kanban_board_access.py --ratchet leaves no diff	S	no
```
