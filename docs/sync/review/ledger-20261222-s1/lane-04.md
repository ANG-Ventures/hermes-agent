# Lane 04 (kanban) ledger, parity slice 1

Card t_52e1212f. Conflict set reproduced with git 2.53.0; fingerprint 04ea59d0d611627a7ed71570d51f58837ef8efb4e7327e1d0cfd4b2b8a61e182 matched. 14 files resolved, plus the extra edit `hermes_cli/kanban_db_boards.py`.

Two things to read first:

1. **OPERATOR-DECISION 1**: the fork's rule "the DB pin outranks an explicit board" is kept. Upstream now says the opposite for some callers. Dispatch behaviour is unchanged by this lane.
2. **FOLLOWUP 1**: `hermes_cli/goals.py` merged without a conflict and is broken. No lane owns it. Goal-mode kanban workers fail on it until it is fixed.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| tools/kanban_tools_schemas.py | combined | Both imports kept. Descriptions keep the fork's brand-neutral wording (t_79ef440f) and gain upstream's "no default outside a worker" (#91431). The `kanban_schedule` text is rewritten: upstream says no timer is created, but the fork's store needs a wake time. | Model-facing strings changed, so prompt caches and any byte pin on them move once. |
| hermes_cli/kanban.py | upstream loop | `stats` prints the statuses of the shared workflow, which adds `review`. The two all-board repair sweeps now pass `include_archived=False`, because an archived board leaves a `board.json` with no DB and `connect()` refuses it. | none found |
| gateway/kanban_watchers.py | combined | Fork's I/O-error report and close handling, inside upstream's `pin_first_board_resolution()`. | none found |
| gateway/kanban_watchers_dispatcher.py | fork removal kept | `auto_decompose_tick` and `_decompose_one` stay deleted (fork e34b8e77b69, S7 C1b). Upstream's pin-first contexts merged in. | none found |
| hermes_cli/kanban_boards.py | fork | `boards switch` stays deleted: the fork has no current-board pointer. | none found |
| hermes_cli/kanban_ops.py | fork, same bytes as the integration tip | The fork's gc goes through `safe_remove_workspace_dir`, which now carries upstream's shared-directory check. The file is in the manifest but not in the commit diff, because nothing changed. | none found |
| plugins/kanban/dashboard/plugin_api.py | combined | Fork's "board required" rule plus upstream's 404 for an archived board. `_ws_board_live` also checks the archived flag: upstream's version accepted an archived board, because the tombstone makes `board_exists` true. | none found |
| tests/tools/test_kanban_tools.py | union | See "Tests". | Not run |
| optional-skills/.../scripts/monitor.py | fork | Every call already goes through the fork's `_kanban()`; it takes upstream's `stdin=DEVNULL`. | none found |
| tools/kanban_tools.py | combined | Fork's bounded `kanban_show` and home-session guard, plus upstream's bare-call answer, live TUI session key (#110068) and `kanban_schedule`. | New worker tool, see "Behaviour changes" |
| tests/hermes_cli/test_kanban_goal_mode.py | union minus one | See "Tests". | Not run |
| hermes_cli/kanban_db_connect.py | combined | Upstream's `_refuse_dead_board_resurrection` added to `connect()` and `init_db()`, after the fork's live-board write guard. Its pin and context-board arms follow the fork's resolver. | Tests that open a board nobody created, FOLLOWUP 4 |
| hermes_cli/kanban_db_workspace.py | combined | Fork's retention keys, choke point and audit log kept. Upstream's scan of other boards for the same directory runs after them. | Needs lane 05, FOLLOWUP 2 |
| hermes_cli/kanban_db.py | combined | Upstream's module split taken; the fork's resolver kept. | OPERATOR-DECISION 1 |
| hermes_cli/kanban_db_boards.py (extra edit) | upstream module, fork bodies | See "Moved functions". | none found |

## Moved functions

All four were compared with the fork's version as text. Only the differences below remain.

- `read_board_metadata`: fork body, including the `enumerating_boards()` extent.
- `write_board_metadata`: fork body, including `_assert_live_board_tree_write_allowed`.
- `list_boards`: fork body. The phantom test now goes through upstream's `_dir_holds_board`.
- `remove_board`: fork body (live-card refusal, audit lines, survivor gate) plus upstream's archive tombstone. Archiving a slug that has only a tombstone left is refused.
- `create_board` also moved. It now clears the archived flag, as upstream does.
- `_dir_holds_board` differs from upstream on purpose: a directory with cards but no `board.json` stays listed. Upstream hides it, which would stop dispatch of real cards.

## Behaviour changes

1. Opening a named board that was never created raises `ValueError`. It used to create an empty board. The default board and a pinned path still create themselves. The two production callers that could have been affected are safe: `kanban_transfer` writes `board.json` first, and the delegations board is created at launch or checked before it is opened.
2. An archived board leaves a `board.json` marked archived. `boards list --all` shows it.
3. Workers get a new tool, `kanban_schedule`. `SCHEDULED_UNTIL=<ISO8601>` in the reason becomes the real wake time. A park with neither that marker nor an event gate is refused. Upstream would park the card with nothing to wake it.
4. A bare `kanban_show` outside a worker returns a pointer to `kanban_list` instead of an error.
5. A workspace directory that a non-terminal card on another board still uses is kept, with a `workspace_cleanup_deferred_shared` event. An empty or foreign `kanban.db` counts as "no cards"; upstream's code would have read it as unknown and kept every workspace.

## The env pin: fork callers

Kept rule: `HERMES_KANBAN_DB` wins over `board=`. When the pin is inherited under a moved `HERMES_HOME`, or points into the machine's real Hermes home, a contradicting explicit board is refused. Upstream's rule: an explicit board wins unless the caller is a dispatched worker, a delegated child, or inside `pin_first_board_resolution()`.

| Caller | Now (fork rule) | Under upstream's rule |
|---|---|---|
| Worker spawn, `kanban_db_dispatch.py` (sets the pin from `board=`) | unchanged | same |
| Worker tools, `kanban_tools._board` via `kanban_board_select` | another board is refused | silently lands on the pinned board |
| Worker shell, `hermes kanban --board other` | refused | the worker is fenced: silently lands on the pinned board |
| `agent/kanban_turn_recovery.py`, `kanban_identity.py`, `delegation_unit_worker.py`, `kanban_linear_out.py` (read the pin itself) | unchanged | same |
| `delegation_context.kanban_path_is_fenced` (compares with the pin) | unchanged | same while the caller is fenced |
| Gateway notifier, cursor writes, dispatcher tick | pin, now also through `pin_first_board_resolution()` | same |
| Other sweeps using `enumerating_boards()` or `enumerating_each()` (watchers, dispatch counts, budget, registry, placement view, identity, work obligations, ops, `boards list`, dashboard counts, repair verbs) | pin | each slug's own DB, unless also moved into pin-first |
| Operator shell or cron with a pin set and an explicit `--board` | refused | the named board |

OPERATOR-DECISION 1: keep the fork's rule (proposed) or take upstream's. Both stop a worker reaching another board. The fork refuses out loud, upstream redirects without a word, and the silent redirect is what t_a1e6e877 and t_d2b884e7 were about. Taking upstream's would let an operator shell with an inherited pin address another board, and would need every `enumerating_boards()` sweep in the table reviewed first.

OPERATOR-DECISION 2: goal mode when the judge cannot be reached. The fork retries, then blocks the card after N failures in a row. Upstream stops on the first failure and leaves the card running. Proposed: keep the fork's. The test file and FOLLOWUP 1 assume that.

## Registry features

| Row | How it survived |
|---|---|
| 1, wake headers | `gateway/kanban_watchers.py` 2013-2017 (`control_wake_identity`, `wake_kind`) and 3742 (`card_id`) are byte-identical to the fork. The only edit in the file is `_kanban_sub_op`, 3890-3913. |
| 37, notify_suppress | `gateway/kanban_watchers.py` 2185, 2235, 2483, 2514: identical to the fork. |
| 38, owner-wake | `gateway/kanban_watchers.py` 2257, 3471 (`mark_carried`), 3847-3849 (tick at the tail): identical to the fork. |
| 39, wake contract | Same lines as 37 and 38. The cursor writes that stop a second wake were probed on a threaded subscription. The canary was not run. |
| 63, tick hot path | `_board_home_config_raw` at `kanban_db.py` 15242 is kept. The sweep throttle and the fork-free `_pid_alive` are in `kanban_db_dispatch.py` 768-797 and 887, which this lane does not own; both are present in the staged tree. `_is_linked_worktree_checkout` (`kanban_db_workspace.py` 1069) now takes upstream's single git call instead of two. |

## Names absent from the result

- Fork `_git_dir`: replaced by upstream's one-call version. No callers left.
- Upstream `_kanban_dispatcher_boot`, `auto_decompose_tick`, `_decompose_one`, `_cmd_boards_switch`, `switch_board`, `_prior_reviewer`, `clear_current_board`, `current_board_path`, `set_current_board`: the fork had already removed them at 05fb9c9f1457. No callers in the staged tree.
- Upstream `_explicit_board_slug`, `_explicit_board_intent_pinned`: new, and they implement the rule in OPERATOR-DECISION 1.

## Tests

- `test_kanban_goal_mode.py`: upstream's two worker-failed tests kept. Upstream's `test_loop_stops_on_judge_transport_failure` dropped; it contradicts the fork's `test_loop_pauses_when_judge_transport_stays_unreachable`, which stays.
- `test_kanban_tools.py`: upstream's `..._is_rekinded` dropped; the fork replaced that contract with a refusal (t_1e0609f4). Two upstream tests were adapted: the description test matches the wording instead of the env var name, and the schedule test expects the wake time in the event.
- Neither file was run. `tests/conftest.py` and the config modules import files other lanes still hold in conflict.

FOLLOWUP: hermes_cli/goals.py needs the merged duplicate removed: delete the three lines starting `if _transport_failed:` in `run_kanban_goal_loop` (about line 2680). The name is never bound there (the call binds `transport_failed`), so each pass raises NameError. No lane owns the file.
FOLLOWUP: hermes_cli/worktree_ops.py (lane 05) needs upstream's signature `_worktree_is_dirty(worktree_path, repo_root, timeout=10)`, with the fork's `--no-optional-locks` kept in the body. This lane passes `repo_root` second. With the fork's signature it would be read as the timeout, and every finished worktree would be kept. The fork's `test_worktree_prune_no_lock_residue.py` calls it with one argument and needs the second.
FOLLOWUP: hermes_cli/_subprocess_compat.py (lane 05) needs `noninteractive_repo_git_env` and `FILTER_DISCOVERY_FAILED` from upstream. `kanban_db_workspace._git` imports both.
FOLLOWUP: tests that open a named board nobody created need `kb.create_board(...)` first, or a phantom made with plain sqlite3. Found by reading, not run: tests/hermes_cli/test_kanban_board_alias.py, test_kanban_phantom_board_warn_once.py, test_kanban_zero_byte_db.py, test_kanban_noncanonical_board_path.py.
FOLLOWUP: tests/hermes_cli/test_kanban_board_path_priority.py (new from upstream) and `test_explicit_board_trumps_env_var_db_override` in test_kanban_boards.py pin upstream's side of OPERATOR-DECISION 1, and one also uses the `HERMES_KANBAN_BOARD` variable the fork removed. Drop those cases if the fork's rule stays; keep the fenced-caller and pin-first cases that pass.
FOLLOWUP: scripts/kanban_board_access_exceptions.json needs four reviewed entries: `kanban_db_boards.py::create_board` (init_db), `async_delegation_kanban.py::launch_unit` (create_board, reclassified by the module split), and `kanban_tools.py::_handle_schedule` (`_board`, `_ok_landed`).
FOLLOWUP: tests/hermes_cli/fixtures/kanban_callsite_map.json needs `python tests/hermes_cli/kanban_callsite_census.py --write` after assembly.

## Checks

- Markers (all four tokens): 0 in all 15 files. Python compiles: 15 of 15. Duplicate function, class or test names: none.
- Names compared with both sides: every absence is listed above.
- ruff F821, F811, F823 against the fork's versions: no new finding. F401: 7 new, all re-exports in `kanban_db.py`.
- Counts of the two conversation-key literals (thread and session) match the fork in every file. A slip of that kind in `_kanban_sub_op` was found in the diff read and fixed; compile and lint had both passed it.
- Behaviour probes, own script, throwaway home: 12 of 12 passed. They ran on a stand-in tree, not the assembled merge: the fork tip plus this lane's files, `kanban_workflow.py` and `kanban_watchers_notifier.py`. Covered: archive and resurrection, unknown board, lost `board.json`, pin rules, a directory shared across boards, live parent workspace, show and schedule tools, dashboard board lookup, threaded cursor write, TUI session key.
- Not covered by the probes: git worktree cleanup (needs lane 05's files), a real dispatcher tick, the wake canary.
